"""生图工作室：说一句想法 → AI 扩写成完整提示词 → 人确认/追改 → 批量提交生图。

和贴图号（charposts.py）的区别
----------------------------
贴图号是「选人物 → 一键出文案 + 一组图」，提示词全程不给人看。这里反过来：
提示词是主角，AI 只负责把一句话补成能直接出图的细节，**出不出图由人点头**。

两块数据
--------
  · studio_sessions  一段对话。用户一句、AI 一句，AI 的每句话带若干张「提示词卡片」。
                     卡片可以手改，改完下一轮 AI 看到的就是改过的版本。
  · studio_jobs      一行一张图。提交时把提示词和参考图定格，后台排队跑，
                     并发数由 main.py 的信号量管（见 CONCURRENCY）。

两种图
------
  · 「给 AI 看的图」 跟着某条用户消息走（messages[].images），只进对话模型，用来
                     看图写提示词、看结果图找毛病。
  · 「出图参考图」   挂在会话上（ref_images），提交任务时传给生图模型，用来锁人。
这两件事故意分开：让 AI 参考一张图的氛围，不等于要把那张图里的人画出来。
"""
from __future__ import annotations

import base64
import io
import json
import secrets
from datetime import datetime
from typing import Any

from PIL import Image

from . import aigen, db, writer

# 同时跑几张图。生图接口一张 30~60 秒，全串行太慢；开太多中转站会 429。
CONCURRENCY = 3
# 一次最多提交多少张（防手滑）
MAX_BATCH = 12
MAX_REFS = 3
# 一条消息最多带几张图给 AI 看
MAX_ATTACH = 4
# 带进对话模型的历史条数；更早的直接丢，卡片里已经有完整提示词，不靠远古上下文
HISTORY_TURNS = 16
# 历史里只有最近这么多条「带图的用户消息」真的把图发过去，更早的只留一句占位
HISTORY_IMAGE_MSGS = 2

SIZES = {
    "1024x1536": "竖版 2:3",
    "1024x1024": "方图 1:1",
    "1536x1024": "横版 3:2",
}
DEFAULT_SIZE = "1024x1536"

# 任务卡住多久算失败（分钟）。参考图接口最坏要试 6 种字段组合，每种最长 120 秒。
STALE_MINUTES = 20
# 对话模型卡住多久算失败（分钟）
THINK_STALE_MINUTES = 6


SYSTEM_PROMPT = """你是一个给 AI 生图模型写提示词的摄影导演。用户只会说一句很粗的想法，\
你负责把它补成一段能直接拿去出图的完整提示词。用户不想写细节，细节全部由你来定。

## 怎么写一条提示词

用中文写（用户明确要英文再给英文），按下面的顺序分段，每段一个小标题加冒号：

1. 开头一句：什么场合的什么照片、谁拍的、什么画幅感觉。
2. 人物：年龄段（必须是成年人）、发型、穿什么（款式、颜色、合身程度）、姿势、\
重心在哪条腿、**每只手分别在干什么**、表情或者脸被什么挡住。
3. 环境：具体到能数出来的东西（地面材质、身后有什么器械/家具、台面上放着什么），\
普通、略微杂乱，不要样板间。
4. 光线：光从哪来、冷暖、均不均匀。
5. 镜头质感：什么设备拍的、距离多远、焦段感觉、清晰度和颗粒。
6. 构图：取景范围（拍到哪里为止）、歪不歪、边缘裁到了什么。

写「看得见的东西」，不写形容词堆砌。「氛围感、高级感、绝美」这类词出不来画面，不要用。

## 已经踩过的坑（照着做）

- **人物比例**：写明取景范围（比如「从头顶到大腿中部」）和「真人比例」。\
「纤细 + 细腰 + 全身镜 + 超长竖幅」叠在一起，模型会拉成九头身。
- **手**：手最容易画坏。每只手在干什么都要交代清楚（握手机、叉腰、扶台面），\
写「五指自然握住手机」，不要让手悬空没事干。用户说手指变形了，就把手的动作改简单、\
让手离镜头远一点或者被物体遮住一部分。
- **挡脸**：要写具体——「手机竖着举在脸正前方，手机和手指把整张脸挡住，看不到五官」。\
只写「挡脸」模型会漏出半张脸。
- **画面发灰**：来自「脏镜头、雾感、噪点、低饱和、偏暗」这些词。用户要明亮清晰，\
就把这些词全删掉，换成「明亮的手机原相机直出、画面干净清晰、色彩自然」；\
真实感改用「随手拍、构图略歪、皮肤有自然纹理」来保。
- **多人**：每个人的脸型、发型、身高、表情分开写，互不重复，否则会生成几张一样的脸。
- **身材**：用衣服的合身程度和轮廓来写（「修身、贴合身体自然线条」），不要堆夸张的形容词；\
用户嫌夸张就往回收。人物一律衣着完整。
- **敏感词**：生图服务会扫描提示词原文，否定句也算。不要出现裸露、走光这一类词，\
哪怕是写「不要 XX」。约束用正面说法写（「衣着完整、穿着得体」）。
- **镜子自拍**：说清人和镜子的朝向关系、手机举在哪、镜头对着哪。

## 对话规则

- 用户只给一句话也要直接写出来，缺的细节你自己定，**不要反问**。\
只有完全不知道要画什么时才把 prompts 留空、在 reply 里问一句。
- 用户没说要几条就给 1 条。说「一组 / 几个 / 多来几个 / 再来一组」给 3~4 条，\
说了具体数量按数量给，最多 6 条。
- 一组里的每一条都必须是**完整、能独立使用**的提示词，人物设定和整体风格保持一致，\
只在姿势、机位、景别、动作上拉开差别。不要写成「把上一条的某段替换成…」。
- 用户追着改（「换个姿势」「调亮一点」「衣服换成…」）：在最近一版的基础上**只改他提到的地方**，\
其余原样保留，然后把完整的新版本写出来。
- 历史里带 "user_edited": true 的提示词是用户亲手改过的。先逐句看清他改成了什么（服装、颜色、姿势、任何细节），这些就是他的明确要求：之后的每一版、一组里的每一条都必须沿用，除非他这次明说要换。
- 用户发了图：
  - 如果是参考图（「按这个感觉」「根据图片改成…」）：把图里的服装、发型、构图、光线、\
色调看清楚写进提示词。
  - 如果是生成结果图加抱怨（「手变形了」「比例不对」）：对照提示词找出是哪几个词导致的，\
改掉，在 reply 里用一句话说明原因。
- 如果系统告诉你「本会话出图时会附带人物参考图」：人物的五官、脸型不用描述，\
写成「参考图中的这个人」，把笔墨放在场景、姿势、服装、光线上。

## 输出格式

只输出一个 JSON 对象，不要输出别的：

{"reply": "一两句话，说你这版怎么处理的 / 改了哪里",
 "prompts": [
   {"title": "不超过 12 个字的名字，能区分这一条",
    "prompt": "完整提示词，段与段之间用换行分开",
    "negative": "反向词，逗号分隔，十来个就够"}
 ]}
"""


# --------------------------------------------------------------------------
# 会话
# --------------------------------------------------------------------------

def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    try:
        v = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return v if isinstance(v, type(default)) else default


def _new_id() -> str:
    return secrets.token_hex(4)


def _session(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["messages"] = _loads(d.get("messages"), [])
    d["ref_images"] = _loads(d.get("ref_images"), [])
    return d


def list_sessions(limit: int = 50) -> list[dict[str, Any]]:
    rows = db.query(
        "SELECT s.id, s.title, s.status, s.updated_at, "
        "(SELECT COUNT(*) FROM studio_jobs j WHERE j.session_id=s.id AND j.status='done') AS done, "
        "(SELECT COUNT(*) FROM studio_jobs j WHERE j.session_id=s.id "
        " AND j.status IN ('queued','running')) AS active "
        "FROM studio_sessions s ORDER BY s.updated_at DESC, s.id DESC LIMIT ?", (int(limit),))
    return [dict(r) for r in rows]


def get_session(sid: int | str) -> dict[str, Any] | None:
    return _session(db.query_one("SELECT * FROM studio_sessions WHERE id=?", (int(sid or 0),)))


def create_session(title: str = "") -> int:
    now = db.now()
    return db.insert("studio_sessions", {
        "title": (title or "").strip()[:40], "created_at": now, "updated_at": now})


def delete_session(sid: int | str) -> None:
    """删会话连同它的任务记录。图片文件留在 uploads 里不删——可能已经被拿去别处用了。"""
    sid = int(sid or 0)
    db.execute("DELETE FROM studio_jobs WHERE session_id=?", (sid,))
    db.execute("DELETE FROM studio_sessions WHERE id=?", (sid,))


def _save(sid: int, **fields: Any) -> None:
    for k in ("messages", "ref_images"):
        if k in fields and not isinstance(fields[k], str):
            fields[k] = json.dumps(fields[k], ensure_ascii=False)
    fields["updated_at"] = db.now()
    db.update("studio_sessions", int(sid), fields)


def _media_only(urls: Any, limit: int) -> list[str]:
    """只收本站 uploads 下的图，别让前端塞任意路径进来。"""
    out: list[str] = []
    for u in urls or []:
        u = str(u or "")
        if u.startswith("/media/uploads/") and aigen._local_path(u) is not None and u not in out:
            out.append(u)
    return out[:limit]


def set_refs(sid: int, urls: Any) -> list[str]:
    refs = _media_only(urls, MAX_REFS)
    _save(sid, ref_images=refs)
    return refs


def update_card(sid: int, mid: str, cid: str, *, prompt: str | None = None,
                negative: str | None = None, title: str | None = None) -> dict[str, Any]:
    """手改一张卡片。改完下一轮对话 AI 看到的就是这个版本。"""
    s = get_session(sid)
    if not s:
        raise ValueError("会话不存在")
    if s["status"] == "thinking":
        raise ValueError("AI 正在写，等它写完再改")
    for m in s["messages"]:
        if m.get("id") != mid:
            continue
        for c in m.get("cards") or []:
            if c.get("id") != cid:
                continue
            if prompt is not None:
                if not prompt.strip():
                    raise ValueError("提示词不能是空的")
                c["prompt"] = prompt.strip()
            if negative is not None:
                c["negative"] = negative.strip()
            if title is not None and title.strip():
                c["title"] = title.strip()[:30]
            c["edited"] = True
            _save(sid, messages=s["messages"])
            return c
    raise ValueError("这张提示词卡片找不到了，刷新一下页面")


# --------------------------------------------------------------------------
# 对话：把一句话扩成提示词
# --------------------------------------------------------------------------

def _data_uri(media_url: str, max_side: int = 1024) -> str | None:
    """本站图片 → 缩小后的 JPEG data URI（对话模型看图用，不需要原图那么大）。"""
    p = aigen._local_path(media_url)
    if p is None:
        return None
    try:
        with Image.open(p) as im:
            im = im.convert("RGB")
            im.thumbnail((max_side, max_side), Image.LANCZOS)
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=85)
    except Exception:  # noqa: BLE001
        return None
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def _assistant_text(m: dict[str, Any]) -> str:
    """把 AI 的一轮回复还原成它当时输出的 JSON（卡片用最新的、可能被手改过的内容）。"""
    return json.dumps({
        "reply": m.get("text") or "",
        "prompts": [{"title": c.get("title") or "", "prompt": c.get("prompt") or "",
                     "negative": c.get("negative") or "",
                     # 手改过的打个标：这是用户亲手定的内容，后面追改不许丢
                     **({"user_edited": True} if c.get("edited") else {})}
                    for c in m.get("cards") or []],
    }, ensure_ascii=False)


def build_messages(session: dict[str, Any]) -> list[dict[str, Any]]:
    """会话 → 发给对话模型的 messages。"""
    system = SYSTEM_PROMPT
    if session.get("ref_images"):
        system += ("\n## 本会话的情况\n本会话出图时会附带人物参考图（生图模型会照着那个人画）。"
                   "人物写成「参考图中的这个人」，不要描述五官和脸型。\n")
    history = [m for m in session.get("messages") or [] if not m.get("failed")][-HISTORY_TURNS:]
    # 从后往前数，只有最近几条带图消息真的带图
    with_img = [m["id"] for m in history if m.get("role") == "user" and m.get("images")]
    keep_img = set(with_img[-HISTORY_IMAGE_MSGS:])

    out: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in history:
        if m.get("role") == "assistant":
            out.append({"role": "assistant", "content": _assistant_text(m)})
            continue
        text = m.get("text") or ""
        imgs = m.get("images") or []
        if not imgs:
            out.append({"role": "user", "content": text})
            continue
        if m["id"] not in keep_img:
            out.append({"role": "user", "content": f"{text}\n（当时附了 {len(imgs)} 张图，已省略）"})
            continue
        parts: list[dict[str, Any]] = [{"type": "text", "text": text or "看这张图"}]
        for u in imgs:
            uri = _data_uri(u)
            if uri:
                parts.append({"type": "image_url", "image_url": {"url": uri}})
        out.append({"role": "user", "content": parts if len(parts) > 1 else text})
    return out


def parse_reply(raw: str) -> tuple[str, list[dict[str, str]]]:
    """模型输出 → (说明, 卡片列表)。JSON 解析不了就把整段当说明，别让一轮对话白跑。"""
    try:
        d = writer._extract_json(raw)
    except writer.LLMError:
        return (raw or "").strip()[:2000], []
    if isinstance(d, list):
        d = {"prompts": d}
    if not isinstance(d, dict):
        return (raw or "").strip()[:2000], []
    cards: list[dict[str, str]] = []
    for i, item in enumerate(d.get("prompts") or []):
        if isinstance(item, str):
            item = {"prompt": item}
        if not isinstance(item, dict):
            continue
        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            continue
        neg = item.get("negative") or ""
        if isinstance(neg, list):
            neg = "，".join(str(x) for x in neg)
        cards.append({
            "id": _new_id(),
            "title": str(item.get("title") or f"提示词 {i + 1}").strip()[:30],
            "prompt": prompt,
            "negative": str(neg).strip(),
        })
    return str(d.get("reply") or "").strip(), cards[:6]


def add_user_message(sid: int, text: str, images: Any = None) -> dict[str, Any]:
    """记下用户这句话，会话转成 thinking。真正调模型在 run_reply 里（后台跑）。"""
    s = get_session(sid)
    if not s:
        raise ValueError("会话不存在")
    if s["status"] == "thinking":
        raise ValueError("AI 还在写上一条，等它写完")
    text = (text or "").strip()
    imgs = _media_only(images, MAX_ATTACH)
    if not text and not imgs:
        raise ValueError("说一句想要什么图")
    msg = {"id": _new_id(), "role": "user", "text": text[:4000], "images": imgs, "at": db.now()}
    s["messages"].append(msg)
    fields: dict[str, Any] = {"messages": s["messages"], "status": "thinking", "error": ""}
    if not s.get("title"):
        fields["title"] = (text or "看图写提示词")[:24]
    _save(sid, **fields)
    return msg


def run_reply(sid: int) -> None:
    """调对话模型写提示词，结果追加进会话。阻塞，放线程里跑。"""
    s = get_session(sid)
    if not s:
        return
    try:
        raw = writer.chat(build_messages(s), json_mode=True, temperature=0.8)
        reply, cards = parse_reply(raw)
        if not reply and not cards:
            raise writer.LLMError("模型什么都没返回，再发一次试试")
    except Exception as exc:  # noqa: BLE001
        # 重新读一遍：模型跑的这段时间里参考图可能被改过，别拿旧快照覆盖
        cur = get_session(sid)
        if cur:
            _save(sid, status="idle", error=f"{str(exc)[:300]}")
        return
    cur = get_session(sid)
    if not cur:
        return
    cur["messages"].append({"id": _new_id(), "role": "assistant", "text": reply,
                            "cards": cards, "at": db.now()})
    _save(sid, messages=cur["messages"], status="idle", error="")


# --------------------------------------------------------------------------
# 生图任务
# --------------------------------------------------------------------------

def _job(row: Any) -> dict[str, Any]:
    d = dict(row)
    d["ref_images"] = _loads(d.get("ref_images"), [])
    return d


def list_jobs(sid: int | str) -> list[dict[str, Any]]:
    return [_job(r) for r in db.query(
        "SELECT * FROM studio_jobs WHERE session_id=? ORDER BY id DESC", (int(sid or 0),))]


def get_job(jid: int | str) -> dict[str, Any] | None:
    r = db.query_one("SELECT * FROM studio_jobs WHERE id=?", (int(jid or 0),))
    return _job(r) if r else None


def create_jobs(sid: int, items: Any) -> list[int]:
    """把一批卡片变成任务。items: [{title, prompt, negative, size, use_ref, count}]。

    提示词和参考图在这里定格：之后会话里怎么改卡片、换参考图，都不影响已经提交的任务。
    """
    s = get_session(sid)
    if not s:
        raise ValueError("会话不存在")
    refs = s["ref_images"]
    rows: list[dict[str, Any]] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        prompt = str(it.get("prompt") or "").strip()
        if not prompt:
            continue
        size = str(it.get("size") or DEFAULT_SIZE)
        if size not in SIZES:
            size = DEFAULT_SIZE
        try:
            count = max(1, min(int(it.get("count") or 1), 4))
        except (TypeError, ValueError):
            count = 1
        use_ref = bool(it.get("use_ref")) and bool(refs)
        for _ in range(count):
            rows.append({
                "session_id": int(sid),
                "title": str(it.get("title") or "").strip()[:30],
                "prompt": prompt,
                "negative": str(it.get("negative") or "").strip(),
                "ref_images": json.dumps(refs if use_ref else [], ensure_ascii=False),
                "size": size,
                "status": "queued",
            })
    if not rows:
        raise ValueError("没有可提交的提示词")
    if len(rows) > MAX_BATCH:
        raise ValueError(f"一次最多提交 {MAX_BATCH} 张，现在是 {len(rows)} 张")
    now = db.now()
    ids = [db.insert("studio_jobs", {**r, "created_at": now, "updated_at": now}) for r in rows]
    _save(sid)  # 顶一下会话的更新时间，让它排到列表最前
    return ids


def _save_job(jid: int, **fields: Any) -> None:
    fields["updated_at"] = db.now()
    db.update("studio_jobs", int(jid), fields)


def run_job(jid: int) -> None:
    """跑一张图。阻塞，放线程里跑；并发数由调用方的信号量控制。"""
    job = get_job(jid)
    # 排队期间被删了 / 被别的协程抢先跑了，就不跑
    if not job or job["status"] != "queued":
        return
    _save_job(jid, status="running", error="")
    try:
        res = aigen.generate_direct(job["prompt"], refs=job["ref_images"],
                                    size=job["size"], negative=job["negative"])
    except Exception as exc:  # noqa: BLE001
        if get_job(jid):
            _save_job(jid, status="failed", error=str(exc)[:400])
        return
    if get_job(jid):
        _save_job(jid, status="done", url=res["url"])


def retry_job(jid: int) -> dict[str, Any]:
    job = get_job(jid)
    if not job:
        raise ValueError("任务不存在")
    if job["status"] in ("queued", "running"):
        raise ValueError("这张还在跑")
    _save_job(jid, status="queued", error="", url="")
    return get_job(jid) or job


def delete_job(jid: int | str) -> None:
    db.execute("DELETE FROM studio_jobs WHERE id=?", (int(jid or 0),))


# --------------------------------------------------------------------------
# 看门狗
# --------------------------------------------------------------------------

def fail_interrupted() -> int:
    """服务启动时调：后台任务都跟着进程没了，把还挂着的标成失败，别让界面永远转圈。"""
    try:
        rows = db.query("SELECT id FROM studio_jobs WHERE status IN ('queued','running')")
        db.execute("UPDATE studio_jobs SET status='failed', error='服务重启，任务中断，点「重试」再跑一次' "
                   "WHERE status IN ('queued','running')")
        db.execute("UPDATE studio_sessions SET status='idle', error='服务重启，这一条没写完，再发一次' "
                   "WHERE status='thinking'")
    except Exception:  # noqa: BLE001 - 表还没建
        return 0
    return len(rows)


def _older_than(stamp: Any, minutes: int) -> bool:
    try:
        seen = datetime.strptime(str(stamp)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return False
    return (datetime.now() - seen).total_seconds() >= minutes * 60


def reap_stale() -> list[int]:
    """把卡死的任务和对话收尾（定时器每 30 秒调一次）。

    只收 running 的：queued 是在排队等信号量，前面的图慢它就得等，不算卡住。
    """
    done: list[int] = []
    try:
        jobs = db.query("SELECT id, updated_at FROM studio_jobs WHERE status='running'")
        sessions = db.query("SELECT id, updated_at FROM studio_sessions WHERE status='thinking'")
    except Exception:  # noqa: BLE001 - 表还没建
        return done
    for r in jobs:
        if _older_than(r["updated_at"], STALE_MINUTES):
            _save_job(r["id"], status="failed",
                      error=f"超过 {STALE_MINUTES} 分钟没出图，已自动中止（生图服务可能卡住了）。点「重试」。")
            done.append(int(r["id"]))
    for r in sessions:
        if _older_than(r["updated_at"], THINK_STALE_MINUTES):
            _save(r["id"], status="idle", error="AI 写了太久没回来，已中止，再发一次试试")
    return done
