"""写稿前查事实：搜新闻 → 抓正文 → 让模型提炼成一张「事实材料」。

为什么要有这一步
----------------
以前写稿只把热搜词条（几个字）交给模型。模型手里没有任何事实，只能写空话，
或者编——2026-12-18 那篇《PEL致歉》通篇没写 PEL 为什么道歉，还「引用」了公告里
根本没有的句子；而新闻里写得清清楚楚：就刺激杯开票异常致歉，原因是接口繁忙。
空话正是 AI 味的来源，后面怎么改写都救不回来。所以先把料备齐，再动笔。

新闻源
------
头条搜索的「资讯」频道（so.toutiao.com，pd=information）。2026-12-18 在生产服务器
上实测过几家：
  · 头条资讯      ✔ 返回标题/来源/发布时间，正文能通过 m.toutiao.com/i{gid}/info/ 拿到
  · Bing 网页     ✘ 给的是官网首页，不是新闻
  · 360 新闻/百度新闻/搜狗  ✘ 反爬，拿不到结果
头条的结果里自媒体不少，所以排序时给正规媒体加权，提炼时要求模型区分
「多家媒体都写了」和「只有一家说」。

对外只有一个入口 research(topic)，**永远不抛异常**：查不到就返回 ok=False，
写稿照常进行（退回老办法），只是日志里会记一笔。
"""
from __future__ import annotations

import html as _html
import json
import re
import time
from typing import Any

import requests

from . import writer
from .imgsource import relevance

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

SEARCH_URL = "https://so.toutiao.com/search"
INFO_URL = "https://m.toutiao.com/i{gid}/info/"

# 抓几篇正文交给模型。多了提炼变慢、互相重复；少了没法交叉印证。
MAX_ARTICLES = 5
# 每篇正文截多长。新闻的事实都在前半截，后面多是背景和评论。
MAX_CHARS = 1800
# 热点稿只认近几天的报道；更早的多半是同名旧闻（搜「PEL 致歉」会搜出半个月前另一件事）
FRESH_DAYS = 4
# 标题和选题的词重合度低于这个数，当作不相关
MIN_RELEVANCE = 0.2

# 正规媒体（来源名包含这些词就算）。排序加权用，也会告诉模型哪几条更可信。
MEDIA = (
    "新华", "人民日报", "人民网", "央视", "央广", "中新", "中国新闻", "光明", "环球", "澎湃",
    "界面", "财新", "第一财经", "每日经济新闻", "每经", "证券时报", "财联社", "21世纪",
    "经济观察", "中国经营报", "新京报", "北京日报", "北青", "北京青年报", "南方都市报",
    "南方+", "红星新闻", "封面新闻", "上游新闻", "极目新闻", "九派", "潇湘晨报", "红网",
    "大象新闻", "扬子晚报", "现代快报", "齐鲁晚报", "钱江晚报", "都市快报", "观察者网",
    "IT之家", "快科技", "36氪", "虎嗅", "钛媒体", "雷峰网", "新浪", "网易", "腾讯新闻",
    "搜狐", "凤凰", "蓝鲸", "时代周报", "中国青年报", "工人日报", "法治日报", "科技日报",
)

_TAG = re.compile(r"<[^>]+>")


def is_media(source: str) -> bool:
    return any(m in (source or "") for m in MEDIA)


def _clean(text: str) -> str:
    text = re.sub(r"</p>|<br\s*/?>|</div>|</h\d>", "\n", text or "", flags=re.I)
    text = _html.unescape(_TAG.sub("", text))
    text = re.sub(r"[ \t\u3000\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


def _ts(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def search(query: str, limit: int = 20) -> list[dict[str, Any]]:
    """头条资讯搜索。返回 [{gid, title, source, time, abstract, media}]，失败返回空表。"""
    try:
        r = requests.get(
            SEARCH_URL,
            params={"keyword": query, "pd": "information", "dvpf": "pc", "source": "input"},
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}, timeout=20)
        r.raise_for_status()
    except requests.RequestException:
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    # 每条结果是一个 <script type="application/json"> 卡片，里面的 data 就是这条新闻
    for attrs, body in re.findall(r"<script([^>]*)>(.*?)</script>", r.text, re.S):
        if "application/json" not in attrs or '"title"' not in body:
            continue
        try:
            d = (json.loads(body) or {}).get("data") or {}
        except ValueError:
            continue
        gid = str(d.get("group_id") or d.get("id") or "")
        title = _clean(str(d.get("title") or ""))
        if not gid or not title or gid in seen or d.get("has_video"):
            continue
        seen.add(gid)
        source = str(d.get("source") or d.get("media_name") or "")
        out.append({
            "gid": gid, "title": title, "source": source,
            "time": _ts(d.get("create_time") or d.get("publish_time")),
            "abstract": _clean(str(d.get("abstract") or "")),
            "media": is_media(source),
        })
        if len(out) >= limit:
            break
    return out


def fetch(gid: str) -> dict[str, Any] | None:
    """拿一篇头条文章的正文。拿不到返回 None。"""
    try:
        r = requests.get(INFO_URL.format(gid=gid), headers={"User-Agent": UA}, timeout=15)
        d = (r.json() or {}).get("data") or {}
    except (requests.RequestException, ValueError):
        return None
    text = _clean(str(d.get("content") or ""))
    if len(text) < 80 or d.get("is_rumor"):
        return None
    return {"title": _clean(str(d.get("title") or "")),
            "source": str(d.get("detail_source") or d.get("source") or ""),
            "time": _ts(d.get("publish_time")), "text": text}


def _queries(topic: str) -> list[str]:
    """热搜词条常常是黏在一起的短语，原样搜一次，把标点换成空格再搜一次。"""
    base = re.sub(r"\s+", " ", (topic or "").strip())
    spaced = re.sub(r"[，,。.！!？?、；;：:\"'“”‘’（）()#|｜]+", " ", base).strip()
    return [q for q in dict.fromkeys([base, spaced]) if q][:2]


def _fmt_time(ts: int) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "时间不详"


def gather(topic: str, *, max_articles: int = MAX_ARTICLES,
           now: float | None = None) -> list[dict[str, Any]]:
    """搜 + 排序 + 抓正文。返回带 text 的文章列表（可能为空）。"""
    now = now or time.time()
    pool: dict[str, dict[str, Any]] = {}
    for q in _queries(topic):
        for it in search(q):
            pool.setdefault(it["gid"], it)
        if len(pool) >= 8:
            break
    scored: list[tuple[float, dict[str, Any]]] = []
    for it in pool.values():
        rel = relevance(topic, it["title"] + " " + it["abstract"])
        if rel < MIN_RELEVANCE:
            continue
        age_days = (now - it["time"]) / 86400 if it["time"] else 99
        if age_days > FRESH_DAYS:
            continue
        # 相关度为主；正规媒体加权；越新越好（一天内的满分，之后线性衰减）
        fresh = max(0.0, 1 - age_days / FRESH_DAYS)
        scored.append((rel + (0.35 if it["media"] else 0) + 0.25 * fresh, it))
    scored.sort(key=lambda x: x[0], reverse=True)

    out: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    titles: list[str] = []
    for _, it in scored:
        if len(out) >= max_articles:
            break
        # 同一家最多两篇；标题几乎一样的通稿只留一篇（各家转的是同一条快讯）
        if per_source.get(it["source"], 0) >= 2:
            continue
        if any(relevance(it["title"], t) > 0.85 and relevance(t, it["title"]) > 0.85
               for t in titles):
            continue
        art = fetch(it["gid"])
        if not art:
            continue
        per_source[it["source"]] = per_source.get(it["source"], 0) + 1
        titles.append(it["title"])
        out.append({**it, "source": art["source"] or it["source"],
                    "time": art["time"] or it["time"],
                    "media": is_media(art["source"] or it["source"]),
                    "text": art["text"][:MAX_CHARS]})
    return out


FACT_PROMPT = """你是公众号的事实核查编辑。下面是关于「{topic}」的 {n} 篇报道。
把里面**关于这件事本身**的事实整理成一张材料卡，给写评论的同事用。

要求：
- 只整理报道里写了的东西，一个字都不许补、不许推测。报道之间有出入就两边都记下来。
- 每条事实后面用【】标出处（来源名）。两家以上都写了的标【多家】。
- 只有自媒体（标了「自媒体」的来源）单方面说、没有媒体或官方印证的，放进 unverified，不要放进 facts。
- 数字、日期、金额、比例、人名、机构名照抄原文，不要四舍五入、不要换说法。
- 原话要一字不差，并写清是谁在什么场合说的；报道里没有直接引语就留空，不要自己拟。
- 如果这些报道说的根本不是「{topic}」这件事，relevant 填 false。

只输出 JSON：
{{
  "relevant": true,
  "event": "一句话说清发生了什么：谁、哪天、做了什么、结果怎样",
  "timeline": ["12月17日 ……【来源】", "……"],
  "facts": ["一条具体事实，带数字或动作【来源】", "……"],
  "quotes": ["谁（身份）在哪说：「原话」【来源】"],
  "sides": ["某一方：他们的说法或诉求【来源】", "另一方：……"],
  "unverified": ["只有单一自媒体来源的说法【来源】"],
  "missing": ["读者会想知道、但报道里都没写的关键信息"]
}}

报道：

{articles}
"""


def _lines(title: str, items: Any) -> list[str]:
    rows = [str(x).strip() for x in (items or []) if str(x).strip()]
    return [f"【{title}】"] + [f"- {x}" for x in rows] if rows else []


def build_brief(topic: str, articles: list[dict[str, Any]]) -> dict[str, Any]:
    """把几篇报道提炼成事实材料。返回 {ok, brief, why}。会调一次模型，可能抛 LLMError。"""
    blocks = []
    for i, a in enumerate(articles, 1):
        kind = "媒体" if a.get("media") else "自媒体"
        blocks.append(f"### 报道{i}｜来源：{a['source']}（{kind}）｜{_fmt_time(a['time'])}\n"
                      f"标题：{a['title']}\n{a['text']}")
    raw = writer.chat([
        {"role": "system", "content": "你是严谨的事实核查编辑，只输出 JSON。"},
        {"role": "user", "content": FACT_PROMPT.format(
            topic=topic, n=len(articles), articles="\n\n".join(blocks))},
    ], json_mode=True, temperature=0.2)
    d = writer._extract_json(raw)
    if not isinstance(d, dict):
        return {"ok": False, "brief": "", "why": "事实提炼没返回可用结果"}
    if d.get("relevant") is False:
        return {"ok": False, "brief": "", "why": "搜到的报道说的不是这件事"}
    parts: list[str] = []
    if str(d.get("event") or "").strip():
        parts.append(f"【一句话】{str(d['event']).strip()}")
    parts += _lines("时间线", d.get("timeline"))
    parts += _lines("已核实的事实", d.get("facts"))
    parts += _lines("原话", d.get("quotes"))
    parts += _lines("各方说法", d.get("sides"))
    parts += _lines("未证实（只有单一自媒体来源，不能当事实写）", d.get("unverified"))
    parts += _lines("报道里没有的信息（不要自己补）", d.get("missing"))
    brief = "\n".join(parts).strip()
    if len(brief) < 60:
        return {"ok": False, "brief": "", "why": "报道里能用的事实太少"}
    return {"ok": True, "brief": brief, "why": ""}


def research(topic: str) -> dict[str, Any]:
    """查事实的总入口。永远不抛异常。

    返回 {ok, topic, brief, sources:[{title, source, time, media}], why, at}。
    ok=False 时 brief 为空，why 说明原因；调用方照常写稿就行。
    """
    out: dict[str, Any] = {"ok": False, "topic": topic, "brief": "", "sources": [],
                           "why": "", "at": time.strftime("%Y-%m-%d %H:%M:%S")}
    topic = (topic or "").strip()
    if not topic:
        out["why"] = "没有选题"
        return out
    try:
        arts = gather(topic)
    except Exception as exc:  # noqa: BLE001 - 新闻源页面结构变了也不能把写稿拖死
        out["why"] = f"新闻搜索出错：{type(exc).__name__}"
        return out
    out["sources"] = [{"title": a["title"], "source": a["source"],
                       "time": _fmt_time(a["time"]), "media": a["media"]} for a in arts]
    if not arts:
        out["why"] = f"近 {FRESH_DAYS} 天没搜到相关报道"
        return out
    try:
        res = build_brief(topic, arts)
    except Exception as exc:  # noqa: BLE001
        out["why"] = f"事实提炼失败：{str(exc)[:120]}"
        return out
    out.update(ok=res["ok"], brief=res["brief"], why=res["why"])
    return out
