"""热搜争议选题打分 —— 移植 weibo-hot-topic-scoring 技能。

一句话判准：**这条能不能让两个普通人在群里吵起来？**
热度是基数，争议才是驱动力。

多维（满分 100）：
    H 热度 20 / V 时效 12 / C 争议 25 / R 代入感 10 / K 传播钩子 10 / S 安全余量 8 / F 领域贴合 15
    total = H + V + C + R + K + S + F

设计取舍：
  · H/R/K/S 用确定性规则算，不让模型编数字（技能里「每维必须写依据」的落地方式）
  · C 争议度必须看语义，一次批量问模型，要求逐条给依据；不做话题页实测时按技能
    第十节把 C 上限压到 18
  · 同事件多词条先合并再评分，否则一个事件会重复计分、把候选名额占满
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import db
from .settings import DATA_DIR

SNAP_DIR = DATA_DIR / "topics_snap"

GRADE_S, GRADE_A, GRADE_B = 75, 65, 55
C_CAP_NO_PROBE = 18        # 没做话题页实测时争议度上限（技能第十节）
C_TOP_N = 8                # 只给热度前 N 条问争议度，别全量问

# --------------------------------------------------------------------------
# 硬排除（技能第二节：一票否决，不参与打分、不占候选名额）
# --------------------------------------------------------------------------

# 单命中即排除
_EXCLUDE_WORDS: list[tuple[str, tuple[str, ...]]] = [
    ("涉政涉军涉外交", (
        "习近平", "总书记", "中央", "人大", "政协", "国务院", "外交部", "国防部",
        "台独", "港独", "疆独", "藏独", "两岸", "一中", "统战", "新疆", "西藏",
        "宗教", "穆斯林", "清真", "活佛", "军队", "军区", "解放军", "武警",
        "导弹", "军演", "战争", "停火", "俄乌", "普京", "泽连斯基", "以色列",
        "加沙", "哈马斯", "伊朗",
    )),
    # 国际政治/外国政要：一律不写（2026-12 实测榜单里这类常居前列）
    ("国际政治/外国政要", (
        "金正恩", "特朗普", "拜登", "哈里斯", "马克龙", "朔尔茨", "岸田", "石破",
        "尹锡悦", "李在明", "内塔尼亚胡", "联合国", "欧盟", "北约", "白宫",
        "制裁", "峰会", "访华", "抵达北京", "国会", "大选", "首相", "总统",
    )),
    # 文娱通稿：颁奖礼、阵容官宣、定档杀青这类没有争议，写了没人想吵
    ("文娱通稿/颁奖礼", (
        "官宣阵容", "首批阵容", "阵容官宣", "大赏", "颁奖", "红毯", "晚会",
        "跨年", "春晚", "片单", "定档", "杀青", "开机仪式", "代言", "官宣代言",
        "演唱会", "巡演", "新歌", "专辑", "综艺", "剧照", "路透",
    )),
    ("企业通稿/新品发布", ("发布会", "融资", "战略合作", "签约仪式", "新品发布", "财报电话会")),
    ("纯体育赛果", ("夺冠", "晋级", "比分", "赛程", "转会", "决赛", "半决赛", "小组赛", "联赛")),
    ("纯明星情感撕扯", ("官宣恋情", "恋情曝光", "分手", "复合", "番位", "粉黑", "粉丝互撕", "塌房")),
    ("拉踩地域/性别/阶层", ("外地人", "某省人", "凤凰男", "剩女", "男人都", "女人都", "穷人")),
]

# 组合命中才排除（避免误杀正常新闻）
_COMBO_EXCLUDE: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = [
    ("未定性刑事案件",
     ("立案", "刑拘", "侦办", "涉嫌", "调查中", "待查", "已被控制"),
     ("判决", "宣判", "裁定", "已判")),
    ("未成年人受害细节",
     ("未成年", "小学生", "儿童", "婴儿", "幼童"),
     ("性侵", "猥亵", "虐待", "受害", "身亡", "坠亡", "自杀")),
    ("消费逝者",
     ("去世", "身亡", "遇难", "离世", "逝世"),
     ("直播", "带货", "炒作", "蹭热", "卖惨")),
]


def hard_exclude_reason(item: dict[str, Any]) -> str:
    """命中返回排除原因，空串表示不排除。"""
    word = (item.get("word") or "")
    label = (item.get("label") or "")
    if item.get("is_ad"):
        return "广告位"
    if label in ("商", "荐"):
        return f"营销/推荐位(label={label})"
    for reason, kws in _EXCLUDE_WORDS:
        if kws and any(k and k in word for k in kws):
            return reason
    for reason, need, unless in _COMBO_EXCLUDE:
        if any(k in word for k in need) and not any(k in word for k in unless):
            return reason
    return ""


# --------------------------------------------------------------------------
# 同事件合并：一个事件常挂「XX回应」「XX道歉」「XX通报」三条
# --------------------------------------------------------------------------

_TAIL = re.compile(
    r"(回应|道歉|通报|声明|官宣|最新|进展|后续|曝光|辟谣|澄清|评论|发声|"
    r"热搜|反转|官方|消息|回应了|再回应|首次)+$")


def _norm(word: str) -> str:
    """去掉 # 空格和尾部修饰词，用于比较「是不是同一个事件」。"""
    w = re.sub(r"[#\s]", "", word or "")
    prev = None
    while prev != w:
        prev = w
        w = _TAIL.sub("", w)
    return w


def event_key(word: str) -> str:
    """粗合并键（展示用）。"""
    return _norm(word)[:10] or (word or "")


def _same_event(a: str, b: str) -> bool:
    """两个词条是否在说同一件事。

    判据（满足一条即可）：
      · 去掉尾部修饰后公共前缀 ≥4 字
      · 公共前缀 ≥3 且其中一条很短（≤6 字），典型是「XX道歉」「XX回应」
      · 整体相似度 ≥0.62（词条常有「被罚30万元」这种中段重合）
    """
    from difflib import SequenceMatcher

    a, b = _norm(a), _norm(b)
    if not a or not b:
        return False
    pre = 0
    for x, y in zip(a, b):
        if x != y:
            break
        pre += 1
    if pre >= 4:
        return True
    if pre >= 3 and min(len(a), len(b)) <= 6:
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.62


def merge_same_event(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同事件的词条合成一条，保留热度最高的作代表，其余进 related。

    技能里强调过：不合并的话，一个事件会占满候选位，争议度还会被重复计算。
    """
    n = len(items)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    for i in range(n):
        for j in range(i + 1, n):
            if _same_event(items[i].get("word") or "", items[j].get("word") or ""):
                union(i, j)

    buckets: dict[int, list[dict[str, Any]]] = {}
    for i, it in enumerate(items):
        buckets.setdefault(find(i), []).append(it)

    out: list[dict[str, Any]] = []
    for group in buckets.values():
        group.sort(key=lambda x: x.get("num") or 0, reverse=True)
        head = dict(group[0])
        head["related"] = [g["word"] for g in group[1:]]
        # 多源覆盖：几个榜上都有这条，说明是真热点不是单站刷的
        srcs: list[str] = []
        for g in group:
            for s in (g.get("sources") or []):
                if s not in srcs:
                    srcs.append(s)
        head["sources"] = srcs
        # Preserve per-source heat provenance; a merged estimate must never
        # relabel the representative as an observed platform metric.
        heat_records = []
        for g in group:
            heat_records.append({
                "source": g.get("source") or ((g.get("sources") or [""])[0]),
                "rank": g.get("rank"), "num": g.get("num"),
                "heat_kind": g.get("heat_kind") or ("observed" if g.get("source") == "weibo" else "unknown"),
                "heat_label": g.get("heat_label") or ("微博榜单实测热度值" if g.get("source") == "weibo" else "热度口径待确认"),
            })
        head["heat_records"] = heat_records
        out.append(head)
    return out


# --------------------------------------------------------------------------
# 快照：判「排位跃升」和「在榜多久」要靠上一次的榜
# --------------------------------------------------------------------------

def _snap_file(day: str | None = None) -> Path:
    day = day or datetime.now().strftime("%Y-%m-%d")
    return SNAP_DIR / f"{day}.json"


def load_snapshot() -> dict[str, dict[str, Any]]:
    """读今天的快照；没有就返回空字典。"""
    f = _snap_file()
    if not f.exists():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def save_snapshot(items: list[dict[str, Any]]) -> None:
    """把这一轮榜单并进今天的快照，保留 first_seen（首次上榜时间）。"""
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    prev = load_snapshot()
    now = datetime.now().isoformat(timespec="seconds")
    for it in items:
        word = it.get("word") or ""
        if not word:
            continue
        old = prev.get(word) or {}
        prev[word] = {
            "rank": it.get("rank"),
            "num": it.get("num"),
            "label": it.get("label") or "",
            "first_seen": old.get("first_seen") or now,
            "last_seen": now,
        }
    try:
        _snap_file().write_text(json.dumps(prev, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# --------------------------------------------------------------------------
# 五维打分
# --------------------------------------------------------------------------

def score_H(num: int) -> tuple[int, str]:
    n = int(num or 0)
    if n >= 1_000_000:
        return 25, f"热度 {n:,}（≥100万）"
    if n >= 700_000:
        return 21, f"热度 {n:,}（70-100万）"
    if n >= 450_000:
        return 17, f"热度 {n:,}（45-70万）"
    if n >= 300_000:
        return 13, f"热度 {n:,}（30-45万）"
    if n >= 150_000:
        return 8, f"热度 {n:,}（15-30万）"
    return 3, f"热度 {n:,}（<15万）" if n else "热度缺失（无 num）"


def score_V(item: dict[str, Any], prev: dict[str, Any] | None,
            now: datetime | None = None) -> tuple[int, str]:
    """时效：上升期优先，见顶/衰减重扣。"""
    now = now or datetime.now()
    v = 0
    notes: list[str] = []
    label = item.get("label") or ""
    if label in ("沸", "新") or item.get("is_new"):
        v += 8
        notes.append(f"label={label or '新'}（上升/争议期）+8")
    old_rank = (prev or {}).get("rank")
    new_rank = item.get("rank")
    if isinstance(old_rank, int) and isinstance(new_rank, int):
        jump = old_rank - new_rank
        if jump >= 5:
            v += 5
            notes.append(f"较上次快照跃升 {jump} 位 +5")

    first_seen = (prev or {}).get("first_seen")
    hours = None
    if first_seen:
        try:
            hours = (now - datetime.fromisoformat(first_seen)).total_seconds() / 3600
        except ValueError:
            hours = None
    if hours is None or hours <= 6:
        v += 2
        notes.append("距首次上榜 ≤6h +2")

    if hours is not None:
        if hours > 36 and label != "沸":
            v -= 6
            notes.append(f"在榜 {hours:.0f}h 无反转 −6")
        elif label == "爆" and hours > 6:
            v -= 4
            notes.append(f"label=爆 且已见顶 {hours:.0f}h −4")
    return v, "；".join(notes) or "无时效信号"


_MONEY = re.compile(r"\d+(\.\d+)?\s*(元|块|万|亿|%|℃|岁|天|个月|年|公里|平)")
_CROWD = ("消费者", "打工人", "家长", "患者", "业主", "用户", "乘客", "学生",
          "员工", "租客", "宝妈", "老人", "孩子", "农民", "外卖员", "司机")
_RESONANCE = ("集体", "多人", "普遍", "网友晒", "大量", "全网", "纷纷", "评论区")


def score_R(item: dict[str, Any]) -> tuple[int, str]:
    word = item.get("word") or ""
    r = 0
    notes: list[str] = []
    if _MONEY.search(word):
        r += 3
        notes.append("有具体金额/数字 +3")
    hit = [c for c in _CROWD if c in word]
    if hit:
        r += 4
        notes.append(f"普通人是当事人（{hit[0]}）+4")
    res = [c for c in _RESONANCE if c in word]
    if res:
        r += 3
        notes.append(f"有群体共鸣信号（{res[0]}）+3")
    return min(r, 10), "；".join(notes) or "无代入感信号"


_CONTRAST = ("竟然", "结果", "反而", "没想到", "离谱", "回应", "道歉", "反转",
             "拒绝", "怒", "被罚", "索赔", "停职", "辞退", "质疑")
_VISUAL = ("视频", "监控", "截图", "照片", "直播", "路透", "录音", "聊天记录")


def score_K(item: dict[str, Any]) -> tuple[int, str]:
    word = re.sub(r"[#\s]", "", item.get("word") or "")
    k = 0
    notes: list[str] = []
    if len(word) <= 15:
        k += 4
        notes.append(f"词条 {len(word)} 字，可压成短标题 +4")
    if any(c in word for c in _CONTRAST):
        k += 3
        notes.append("有反差/冲突钩子 +3")
    if any(c in word for c in _VISUAL):
        k += 3
        notes.append("有画面素材 +3")
    return min(k, 10), "；".join(notes) or "无传播钩子"


_JUVENILE = ("未成年", "小学生", "初中生", "高中生", "儿童", "婴儿", "幼童", "幼儿园")
_DEAD = ("去世", "身亡", "遇难", "离世", "逝世", "殉职", "猝死", "死亡")
_UNJUDGED = ("涉嫌", "被抓", "被捕", "拘留", "控制")


def score_S(item: dict[str, Any]) -> tuple[int, str]:
    word = item.get("word") or ""
    s = 10
    notes: list[str] = []
    if item.get("label") in ("商", "荐"):
        s -= 5
        notes.append("营销/推荐位 −5")
    if any(w in word for w in _JUVENILE):
        s -= 5
        notes.append("涉未成年 −5")
    if any(w in word for w in _DEAD):
        s -= 5
        notes.append("涉逝者 −5")
    if any(w in word for w in _UNJUDGED):
        s -= 3
        notes.append("指名未判决当事人 −3")
    return max(s, 0), "；".join(notes) or "无风险项"


# --------------------------------------------------------------------------
# C 争议度：四问，必须给依据
# --------------------------------------------------------------------------

CONTROVERSY_PROMPT = """你在给多平台热点做「争议度」评估。这是选题打分里权重最高的一维（30 分）。

对每个词条回答四个问题，**每问都必须落到具体依据上，写不出依据就给 0 分**：

1. 有没有两个以上立场对立、且都站得住脚的阵营？（0-10）
   三方以上各有正当理由→10；两方对撕→7；一方被骂但无有效反方→3；一边倒通报喜报→0
2. 话题页是否真在对撕（不是齐骂同一对象）？（0-8）
   明显分两派→8；有零星反方→4；清一色同调→0
3. 责任归属是否不清（谁该负责、算不算错，有得争）？（0-7）
   定性本身有争议→7；责任清晰但处罚轻重可争→4；责任毫无争议→0
4. 有反转 / 二次反转 / 当事人回应激化矛盾吗？（0-5）
   已反转→5；预计 24h 内可能反转→3；无→0

注意区分第 1 问和第 2 问：有对立但没吵起来（双方都体面表态）→ 第 1 问给分、第 2 问低分；
没有对立但齐骂一个对象 → 两问都低分。**别把「全网都在骂」当成争议度高。**

另外给一个「争议轴心」：如果决定写这条，从哪个角度切最不容易和已有稿子撞（一句话，10 字内）。

词条清单（格式：词条 | 热度 | 标签 | 是否新上榜）：
{items}

只输出 JSON，键是词条原文（一字不改），值形如：
{{"词条原文": {{"c1": 0, "c2": 0, "c3": 0, "c4": 0, "axis": "争议轴心", "evidence": "一句话写清两派各自说什么"}}}}
不要输出别的。"""


def score_C(items: list[dict[str, Any]], use_llm: bool = True) -> dict[str, dict[str, Any]]:
    """批量评估争议度。失败时退回规则粗判（并标注 degraded）。"""
    top = sorted(items, key=lambda x: x.get("num") or 0, reverse=True)[:C_TOP_N]
    if not top:
        return {}

    out: dict[str, dict[str, Any]] = {}
    if use_llm:
        from . import writer

        lines = "\n".join(
            f"- {it['word']} | {it.get('heat_label') or ('微博榜单实测值' if it.get('source') == 'weibo' else '热度口径待确认')} "
            f"| {it.get('num') or 0:,} | {it.get('label') or '—'} | "
            f"{'新' if it.get('is_new') else '—'}"
            for it in top)
        try:
            raw = writer.chat([
                {"role": "system", "content": "你是中文新闻编辑，擅长判断舆论争议结构，只输出 JSON。"},
                {"role": "user", "content": CONTROVERSY_PROMPT.format(items=lines)},
            ], json_mode=True, temperature=0.3, timeout=180)
            data = json.loads(raw)
            if isinstance(data, dict):
                for it in top:
                    got = data.get(it["word"])
                    if not isinstance(got, dict):
                        continue
                    c1 = max(0, min(10, int(got.get("c1") or 0)))
                    c2 = max(0, min(8, int(got.get("c2") or 0)))
                    c3 = max(0, min(7, int(got.get("c3") or 0)))
                    c4 = max(0, min(5, int(got.get("c4") or 0)))
                    out[it["word"]] = {
                        "c": c1 + c2 + c3 + c4,
                        "parts": [c1, c2, c3, c4],
                        "axis": str(got.get("axis") or "").strip()[:20],
                        "evidence": str(got.get("evidence") or "").strip()[:120],
                        "degraded": False,
                    }
        except Exception:  # noqa: BLE001 - 模型挂了不该让选题整条链断
            pass

    # 没拿到结果的走规则粗判：宁可给低分，也不让它凭热度上位
    for it in top:
        if it["word"] in out:
            continue
        word = it["word"]
        c1 = 7 if it.get("caution") else 3
        c2, c3, c4 = 4, 4, 0
        out[word] = {
            "c": c1 + c2 + c3 + c4,
            "parts": [c1, c2, c3, c4],
            "axis": "",
            "evidence": "模型未返回，按规则粗判",
            "degraded": True,
        }
    return out


# --------------------------------------------------------------------------
# 汇总、排序、决策卡
# --------------------------------------------------------------------------

def score_all(items: list[dict[str, Any]], *, use_llm: bool = True,
              probed: bool = False, domain: str = "") -> dict[str, Any]:
    """对全部候选打分。返回 {ranked, excluded, snapshot_size}。"""
    prev_snap = load_snapshot()
    now = datetime.now()

    kept: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    for it in items:
        reason = hard_exclude_reason(it)
        if reason:
            excluded.append({"word": it.get("word") or "", "reason": reason})
        else:
            kept.append(it)

    kept = merge_same_event(kept)
    domain_terms = [x.strip().lower() for x in re.split(r"[,，、/|\\s]+", domain or "") if len(x.strip()) >= 2]
    for it in kept:
        word = (it.get("word") or "").lower()
        sources = it.get("sources") or ([it.get("source")] if it.get("source") else [])
        fit_terms = [term for term in domain_terms if term in word]
        # 直接词面关联优先；领域语义只作为小幅辅助，避免仅因宽泛分类虚高。
        fit_score = min(15, 5 * len(fit_terms))
        if not fit_score and domain:
            try:
                from .topics import category_for_domain, classify_category
                domain_category = category_for_domain(domain)
                item_category = it.get("category") or classify_category(it.get("word") or "")
                if domain_category and domain_category == item_category:
                    fit_score = 5
                    fit_terms = [f"分类匹配:{domain_category}"]
            except Exception:  # noqa: BLE001 - 分类仅提供辅助信号
                pass
        it["fit_terms"] = fit_terms
        it["fit_score"] = fit_score
        it["sources"] = sources
    c_map = score_C(kept, use_llm=use_llm)

    ranked: list[dict[str, Any]] = []
    for it in kept:
        prev = prev_snap.get(it.get("word") or "")
        h, h_why = score_H(it.get("num") or 0)
        heat_kind = it.get("heat_kind")
        if heat_kind == "estimated_rank" or it.get("heat_is_estimate"):
            h = round(h * 0.4)
            h_why += "；来源仅提供榜单名次，估算热度按 40% 计入"
        elif heat_kind == "rank_only" or (not it.get("num") and it.get("source") not in (None, "weibo")):
            h = 0
            h_why = "只有榜单名次，无热度值"
        v_raw, v_why = score_V(it, prev, now)
        # Aging can subtract points below zero; normalize the V dimension to
        # its documented 0–15 range before scaling, so the shown components sum
        # exactly to the 100-point total.
        v = max(0, min(15, v_raw))
        r, r_why = score_R(it)
        k, k_why = score_K(it)
        s, s_why = score_S(it)
        c_info = c_map.get(it["word"]) or {"c": 0, "parts": [0, 0, 0, 0],
                                           "axis": "", "evidence": "未评估", "degraded": True}
        c = c_info["c"]
        capped = False
        if not probed and c > C_CAP_NO_PROBE:
            c = C_CAP_NO_PROBE
            capped = True
        fit_score = int(it.get("fit_score") or 0)
        # Scale each raw component to its declared share. Component caps now sum
        # exactly to 100: H20/V12/C25/R10/K10/S8/F15.
        dims = {
            "H": round(h * 20 / 25),
            "V": round(v * 12 / 15),
            "C": round(c * 25 / 30),
            "R": r,
            "K": k,
            "S": round(s * 8 / 10),
            "F": fit_score,
        }
        # Clamp both displayed components and the final total. V can be negative
        # when a topic has aged out; otherwise the purported 100-point scale could
        # become negative even though total was described as non-negative.
        total = max(0, min(100, sum(dims.values())))
        ranked.append({
            "fit_score": fit_score,
            "fit_terms": it.get("fit_terms") or [],
            **it,
            "dims": dims,
            "why": {"H": h_why, "V": v_why, "C": c_info["evidence"], "R": r_why,
                    "K": k_why, "S": s_why},
            "c_parts": c_info["parts"],
            "c_capped": capped,
            "c_degraded": c_info.get("degraded", True),
            "axis": c_info.get("axis") or "",
            "total": total,
            "grade": grade_of(total),
        })

    # 排序：总分降序；同分差 ≤2 时 C 高者优先，再 V 高者优先
    ranked.sort(key=lambda x: (-x["total"], -x["dims"]["C"], -x["dims"]["V"]))
    return {"ranked": ranked, "excluded": excluded, "probed": probed}


def grade_of(total: int) -> str:
    if total >= GRADE_S:
        return "S"
    if total >= GRADE_A:
        return "A"
    if total >= GRADE_B:
        return "B"
    return "—"


def decision_card(ranked: list[dict[str, Any]], excluded: list[dict[str, str]],
                  picked: dict[str, Any] | None, *, slot: str = "auto",
                  source_line: str = "", probed: bool = False,
                  degraded: str = "") -> str:
    """技能第七节的决策卡，原样写进 jobs.log / topics.note 方便事后复盘。"""
    now = datetime.now()
    head = [f"SLOT: {slot} | {now.strftime('%Y-%m-%d')}",
            f"榜单源: {source_line or 'weibo'} | 抓取 {now.strftime('%H:%M')}",
            f"入评 {len(ranked)} 条 / 硬排除 {len(excluded)} 条"
            + ("" if probed else "（未做话题页实测，C 上限 18）")]
    if degraded:
        head.append(f"降级说明: {degraded}")
    body: list[str] = []
    for i, it in enumerate(ranked[:5], 1):
        d = it["dims"]
        src_txt = ""
        srcs = it.get("sources") or []
        if srcs:
            src_txt = f"  来源: {'+'.join(srcs)}" + ("（多源共现）" if len(srcs) > 1 else "") + "\n"
        body.append(
            f"RANK{i} 《{it['word']}》 num={it.get('num') or 0:,} "
            f"heat={it.get('heat_label') or ('微博榜单实测值' if it.get('source') == 'weibo' else '热度口径待确认')} "
            f"rank={it.get('rank')} "
            f"FIT+{it.get('fit_score', 0)} terms={','.join(it.get('fit_terms') or []) or '—'} "
            f"label={it.get('label') or '—'} is_new={1 if it.get('is_new') else 0}\n"
            + src_txt
            + f"  H{d['H']} V{d['V']} C{d['C']} R{d['R']} K{d['K']} S{d['S']} F{d['F']} "
            f"→ TOTAL {it['total']} [{it['grade']}]\n"
            + (f"  相关词条: {' '.join(it['related'])}（同一事件，已合并）\n" if it.get("related") else "")
            + f"  争议实况: {it['why']['C'] or '—'}\n"
            f"  轴心: {it['axis'] or '待定'}"
        )
    if excluded:
        body.append("硬排除: " + " / ".join(f"{e['word']}({e['reason']})" for e in excluded[:8]))
    tail = (f"DECISION: 采用 RANK1《{picked['word']}》，轴心「{picked.get('axis') or '待定'}」"
            if picked else "DECISION: 今日无合规可写热点（全部低于阈值）")
    if ranked:
        fit_summary = " / ".join(
            f"{x.get('word','')}(+{x.get('fit_score', 0)})" for x in ranked[:5])
        body.append("领域贴合加分：" + fit_summary)
    return "\n".join(head + [""] + body + [""] + [tail])


def pick(items: list[dict[str, Any]], *, slot: str = "auto", use_llm: bool = True,
         probed: bool = False, source_line: str = "", domain: str = "") -> dict[str, Any]:
    """主入口：打分 → 排序 → 取一条。

    选题取舍原则（宁可出稿，不许空档）：优中选优，差中选优。
      1. 先挑过 55 分的（B 档及以上）
      2. 没有就把线降到 50，取最高分那条
      3. 还不到 50，直接取全榜最高分硬写，标注「弱热点日」
      4. 只有当**全部候选都被硬排除**（一条入评的都没有）时才不写——
         那种情况是真的没得写，不是分低
    """
    save_snapshot(items)
    result = score_all(items, use_llm=use_llm, probed=probed, domain=domain)
    ranked = result["ranked"]

    picked: dict[str, Any] | None = None
    degraded = ""
    if ranked:
        picked = next((x for x in ranked if x["total"] >= GRADE_B), None)
        if picked is None:
            picked = next((x for x in ranked if x["total"] >= 50), None)
            if picked is not None:
                degraded = f"无候选过 {GRADE_B} 分，已降到 50 分线取最高分"
            else:
                picked = ranked[0]          # 差中选优：全榜最高分也要写
                degraded = "弱热点日：全场无候选到 50 分，取最高分硬写（按技能第十节 L1 降级）"

    card = decision_card(ranked, result["excluded"], picked, slot=slot,
                         source_line=source_line, probed=probed, degraded=degraded)
    if picked is None:
        reason = "全部候选都命中了硬排除（涉政/案件/通稿/广告等），确实没有可写的题"
    else:
        reason = (picked.get("why", {}).get("C")
                  or ("弱热点日：无高分题，取相对最优" if degraded else ""))
    return {
        "item": picked,
        "ranked": ranked,
        "excluded": result["excluded"],
        "card": card,
        "total": picked["total"] if picked else 0,
        "grade": picked["grade"] if picked else "—",
        "axis": (picked or {}).get("axis") or "",
        "degraded": degraded,
        "weak_day": bool(degraded),
        "decision_reason": reason,
    }
