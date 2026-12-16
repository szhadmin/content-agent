"""虚拟人物 · 图文生成（贴图号用）。

一条记录 = 一段文案 + N 张同一个人物的图，生成完存进「生成记录」，
可以反复查看、复制文案、单独重生成某张、删掉。

和「文章配图」的区别：
  · 文章配图是给公众号长文做插图的，一张图一个场景，跟着稿件走；
  · 这里是**贴图号**的成品：先有文案，再按文案配 N 张连贯的图（同一个人的一天），
    不绑文章、不投递，独立成记录，能单独拿出来发。

流程：建记录（status=generating）→ 写文案（没给就调模型）→ 拆 N 个画面 →
逐张生成（每张落 uploads）→ 收尾。前端轮询 get_post 看进度。
"""
from __future__ import annotations

import json
import random
import re
import threading
from typing import Any

from . import aigen, characters, db, writer

MAX_IMAGES = 9          # 一次最多几张
MIN_IMAGES = 1

# 同一时间只跑一条：生图是重活，并发跑会把生图服务打到限流
_LOCK = threading.Lock()
_running: set[int] = set()
# 正在换单张的记录（换图要 50 秒，期间再点别的图会拿旧快照把前一张写回去）
_regen_busy: set[int] = set()


# --------------------------------------------------------------------------
# 存取
# --------------------------------------------------------------------------

def _loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (list, dict)):
        return raw
    try:
        v = json.loads(raw or "")
        return v if isinstance(v, type(default)) else default
    except (ValueError, TypeError):
        return default


def _row(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["images"] = _loads(d.get("images"), [])
    d["scenes"] = _loads(d.get("scenes"), [])
    return d


def list_posts(character_id: int | None = None, limit: int = 20) -> list[dict[str, Any]]:
    if character_id:
        rows = db.query(
            "SELECT * FROM char_posts WHERE character_id=? ORDER BY id DESC LIMIT ?",
            (int(character_id), int(limit)))
    else:
        rows = db.query("SELECT * FROM char_posts ORDER BY id DESC LIMIT ?", (int(limit),))
    return [_row(r) for r in rows]


def get_post(pid: int | str) -> dict[str, Any] | None:
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return None
    if pid <= 0:
        return None
    r = db.query_one("SELECT * FROM char_posts WHERE id=?", (pid,))
    return _row(r) if r else None


def create_post(character_id: int, *, want: int = 3, caption: str = "",
                scenes: list[str] | None = None, account_id: int = 0,
                style: str = "") -> int:
    now = db.now()
    want = max(MIN_IMAGES, min(int(want or 3), MAX_IMAGES))
    pid = db.insert("char_posts", {
        "character_id": int(character_id),
        "account_id": int(account_id or 0),
        "title": "",
        "caption": (caption or "").strip(),
        "want": want,
        "images": "[]",
        "scenes": json.dumps([s for s in (scenes or []) if str(s).strip()], ensure_ascii=False),
        "style": (style or "").strip(),
        "status": "generating",
        "stage": "排队中",
        "log": f"[{db.now()[11:16]}] 已创建，等 {want} 张图\n",
        "error": "",
        "created_at": now,
        "updated_at": now,
    })
    return pid


def delete_post(pid: int | str) -> None:
    db.execute("DELETE FROM char_posts WHERE id=?", (int(pid or 0),))


# 生成卡住多久算失败（分钟）。生图偶尔会挂死，记录就会永远停在「生成中」，
# 界面上只剩一个转不完的圈，也看不出是失败了。给得比文章宽一点：一条最多 9 张图。
STALE_MINUTES = 25


def reap_stale_posts(minutes: int | None = None) -> list[int]:
    """把卡在 generating 的记录标失败（和文章那套看门狗一个思路）。"""
    from datetime import datetime

    try:
        limit = int(minutes if minutes is not None else STALE_MINUTES)
    except (TypeError, ValueError):
        limit = STALE_MINUTES
    if limit <= 0:
        return []

    now = datetime.now()
    done: list[int] = []
    try:
        rows = db.query("SELECT id, updated_at FROM char_posts WHERE status='generating'")
    except Exception:  # noqa: BLE001 - 表还没建
        return []
    for r in rows:
        try:
            seen = datetime.strptime(str(r["updated_at"])[:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            continue
        if (now - seen).total_seconds() < limit * 60:
            continue
        db.update("char_posts", r["id"], {
            "status": "failed", "stage": "failed",
            "error": f"生成超过 {limit} 分钟没有进展，已自动中止（生图服务可能卡住了）。"
                     "点「重跑」再来一次。",
        })
        done.append(int(r["id"]))
    return done


def _save(pid: int, **fields: Any) -> None:
    fields["updated_at"] = db.now()
    db.update("char_posts", pid, fields)


def _log(pid: int, line: str) -> None:
    post = get_post(pid)
    if not post:
        return
    stamp = db.now()[11:16]
    text = (post.get("log") or "") + f"[{stamp}] {line}\n"
    # 日志留最后 4000 字，别把库撑大
    _save(pid, log=text[-4000:])


def _stage(pid: int, stage: str, log_line: str = "") -> None:
    _save(pid, stage=stage)
    if log_line:
        _log(pid, log_line)


# --------------------------------------------------------------------------
# 文案与画面（模型）
# --------------------------------------------------------------------------

CAPTION_PROMPT = """你在给一个「贴图号」写配图文案。这个号的固定人物是：{who}

人物设定：{appearance}
画面偏好：{scene_hint}

这次要配 {want} 张图。{hint}

写一段文案，要求：
1. **第一人称**，像本人发朋友圈/小红书那样说话，不要公众号腔、不要「首先其次」。
2. 长度 80~200 字。开头一句就能勾住人（具体的时间、地点、动作、一个细节）。
3. 中间写 2~3 个具体的小场景或感受，**要和 {want} 张图对得上**（看图的人能顺着文案往下翻）。
4. 结尾一句轻互动或自我吐槽，不要喊口号、不要升华。
5. 可以带 1~3 个 emoji，但别堆。
6. 不要写「图1」「第一张」这种指代。

只输出文案正文，不要标题、不要解释、不要引号。"""


# 没给题材时随机给一个落脚点。不给的话模型十次有八次写「海边、晚霞、咖啡」，
# 整个号翻下来全是同一种小清新。
_TOPIC_SEEDS = [
    "下班路上", "菜市场或超市", "出租屋里做饭", "挤地铁或等公交", "取快递拆快递",
    "夜宵摊或路边小店", "洗衣服晾衣服收拾屋子", "公司茶水间或工位", "下雨天出门",
    "小区楼下遛弯", "周末睡到中午", "剪头发或去医院这类跑腿的事", "和朋友吃饭",
    "一个人逛商场", "深夜睡不着",
]


def _write_caption(ch: dict[str, Any], want: int, hint: str = "") -> str:
    who = ch.get("name") or "一个普通人"
    prompt = CAPTION_PROMPT.format(
        who=who,
        appearance=(ch.get("appearance") or "（未填写）")[:300],
        scene_hint=(ch.get("scene_hint") or "（未填写）")[:120],
        want=want,
        hint=(f"这次的题材方向：{hint}" if hint
              else f"题材：写日常里的一件小事，这次从「{random.choice(_TOPIC_SEEDS)}」里找。"),
    )
    out = writer.chat([
        {"role": "system", "content": "你是中文社交媒体文案写手，只输出文案正文。"},
        {"role": "user", "content": prompt},
    ], temperature=0.9, timeout=180)
    return (out or "").strip().strip('"').strip("“”")


SCENE_PROMPT = """下面是一段要发的文案，和它固定的人物。请你回想一个普通人手机相册里真实存着的照片，
把这段文案配成 {want} 张**手机随手拍**，按时间顺序推进。

人物：{who}
人物设定：{appearance}

文案：
{caption}

真实相册里的照片是这样的：人多半没在看镜头，手上正忙着一件事；有的只拍到背影或半张脸，
有的干脆只拍到自己的手和眼前的东西；背景里有路人、杂物；光线经常不好。
不是每张都「人物居中、半身、脸清清楚楚」——那是写真，不是相册。

每张图填下面 8 项，每项一个短句，写看得见的东西，不写形容词和心情：

- view（谁在拍）只填下面的名字，不要抄后面的说明；{want} 张之间不要重复：
{views}
- moment（这一瞬间她正在做什么）：先写清她是站着、坐在哪、还是在走，
  再写一个**做到一半**的具体动作 + 眼睛正看着什么东西。
  动作要简单：一只手最多拿一样东西，不要多人互动、弯腰、跳跃、递东西。
  **数清楚手**：前置自拍、对镜自拍、第一人称这三种，她有一只手正举着手机，
  只剩一只手能拿东西；别的东西得放在桌上、地上或挂在身上，不会自己悬着。
  表情不要单独写，让它从动作里带出来——咬着吸管、刚咬了一口在嚼、被风吹得眯起眼、
  盯着手机屏幕笑出来、话说到一半、被什么逗得低头笑。
  露脸的照片里她是自然耐看的：松弛、没防备，但不是丑照——不要闭着眼、不要满嘴食物、不要翻白眼。
  不要出现这些摆拍动作：托腮、撩头发、歪头、嘟嘴、比耶、望向远方、回眸。
- look（这一刻头发和脸的状态）：比如刘海被风吹开、马尾松了掉下来几缕、头发随手夹在脑后、
  口罩挂在下巴、一边头发别在耳后、帽衫的帽子压着头发。默认素颜，嘴唇是本来的颜色。
  脸色就是正常的脸色，不要每张都写鼻尖红、脸颊红、嘴唇干。
  头发和脸是干的——除非文案写了淋雨或运动，不要写出汗、湿头发、满脸油光。
  第一人称那张没有脸，这一项改写手或脚的样子（手背上的沙、指甲、袖口）。
- light（现场的光）：先写这是一天里的什么时候（按文案来：上午、中午、傍晚、夜里），
  再写唯一的主要光源和它在她身上的后果。白天在户外就是天光，不要写成亮着灯的夜市。
  比如「便利店冷白顶灯，脸色发青」「背对夕阳，脸在暗处」「只有手机屏幕的光打在下巴上」。
- around（画面里一样没人会特意摆的生活痕迹）：路人的半个身子、停着的电动车、
  桌上的杯子和纸巾、她放在旁边的包和鞋、晾着的衣服、路牌栏杆。要符合地点，
  一张写一样就够，不要张张都是垃圾。
- flaw（这张照片哪里没拍好）选一个，{want} 张之间不要重复：
  人不在画面中间 / 头顶被画面切掉 / 走动中拍的有点糊 / 画面是歪的 /
  天空或灯过曝成一片白 / 夜里噪点明显 / 镜子上有水渍和指纹 / 画面下半截留了太多地面或桌面
- home：这张是不是在她自己家里（true / false）。
- bag：这一刻包是不是还背在身上（true / false）。走在路上、逛街、挤地铁是 true；
  到了家、在工位或会议室坐下、在餐桌前吃饭，包已经放下了，是 false。

整组的要求：
1. {face_rule}
2. 地点和细节必须来自文案，不要自己加文案里没有的大场面。
   同一样东西（包、鞋、杯子）在一张图里只出现一次，位置前后别矛盾。
3. 表情跟着文案的情绪走：累就是累，烦就是烦，真好笑才笑，不要每张都在笑，也不要每张都面无表情。
   文案里有好笑、热闹、狼狈的时刻（被烫到、被逗笑、输了、被骂），就挑那一下来拍，
   让至少一张里她的脸是「动着的」：笑出声、龇牙吸气、皱着脸、正在说话。
4. 眼睛看镜头的那一张，她得对镜头有反应——多半是笑着的（咧嘴笑、憋着笑、边笑边说话）；
   不要面无表情地盯着镜头，也不要板着脸、皱着脸对镜头。
5. 在家里的画面，外出的包和鞋已经放下了，moment 和 around 里不要再写她背着包、穿着外出的鞋。

只输出 JSON：
{{"scenes": [{{"view": "…", "moment": "…", "look": "…", "light": "…", "around": "…", "flaw": "…", "home": false, "bag": true}}]}}"""


# 视角：名字给文本模型选，说明由代码拼进画面描述。
# 以前把说明也写在选项里，模型会把整段说明抄进 view 字段，画面描述一下长出一倍。
_VIEWS: dict[str, str] = {
    "前置自拍": "她伸直手臂举着手机自拍，只拍到胸口以上和身后的环境，脸偏在画面一侧",
    "对镜自拍": "她对着镜子举手机拍，手机挡住一部分脸",
    "朋友抓拍": "朋友在旁边顺手拍的，她没发现",
    "朋友从身后拍": "朋友在她身后拍的，只看到背影或侧后方",
    "第一人称": "她自己举着手机往前或往下拍，镜头里是她眼前的东西，只带到她的一只手或腿脚",
    "定时拍": "手机立在一边定时拍的，离得远，人在画面里比较小",
}


def _view_text(view: str) -> str:
    """「前置自拍」→「前置自拍（她伸直手臂…）」。模型没按名字填就原样用。"""
    view = view.strip()
    for name, desc in _VIEWS.items():
        if view.startswith(name):
            return f"{name}（{desc}）"
    return view[:40]


def _face_rule(want: int) -> str:
    """一组里露脸的配额。全是清楚的正脸就是写真集，不是相册。"""
    if want <= 1:
        return "这一张不要正对镜头，眼睛看着手上的事。"
    if want == 2:
        return "两张里最多一张眼睛看镜头；另一张是侧脸、低头或背影。"
    return (f"{want} 张里最多一张眼睛看镜头；至少一张完全看不到正脸"
            "（背影、第一人称、或脸被手机/头发/帽檐挡住）；其余是侧脸或低头。")


def _scene_text(item: Any) -> str:
    """把模型给的 6 项拼成一句能直接交给生图模型、也能给人看的画面描述。

    记录里 scenes 一直存的是字符串（界面显示、换一张都按字符串用），所以这里不改存储结构。
    """
    if isinstance(item, str):
        return item.strip()
    if not isinstance(item, dict):
        return ""
    g = lambda k: str(item.get(k) or "").strip().rstrip("。.；; ")  # noqa: E731
    view, moment = g("view"), g("moment")
    if not moment:
        return ""
    parts = [f"{_view_text(view)}：{moment}" if view else moment]
    if g("look"):
        parts.append(g("look"))
    if g("light"):
        parts.append(f"光线：{g('light')}")
    if g("around"):
        parts.append(f"画面里还拍进了{g('around')}")
    if g("flaw"):
        parts.append(f"这张没拍好的地方：{g('flaw')}")
    yes = lambda k: str(item.get(k)).strip().lower() == "true"  # noqa: E731
    # aigen._snap_prompt 认这两句话：在家就不背包、不穿外出的鞋；坐下了就不背包
    if yes("home"):
        parts.append(aigen.HOME_MARK)
    elif "bag" in item and not yes("bag"):
        parts.append(aigen.BAG_OFF_MARK)
    return "。".join(parts) + "。"


OUTFIT_PROMPT = """给下面这组照片定一套服装——同一条内容里的所有图都必须穿这一套。

人物设定：{appearance}
文案：{caption}
画面清单：
{scenes}

要求：
1. 一整套日常穿着：上衣、下装、鞋、随身配饰（包/帽/首饰），写清颜色和材质。
2. 必须符合文案里的季节、地点、天气（夏天海边就别写羽绒服）。
3. 一句话，60 字以内。**直接写穿着本身**，不要「她穿着一套…」这种开头。
   身上穿的和出门带的分开写，中间用「；随身：」隔开，写成
   「雾蓝色短袖针织衫、深灰直筒牛仔裤；随身：白色运动鞋、黑色斜挎小包」这样。
   「随身：」后面放鞋、包、帽子、外套这些回到家就会脱下放下的东西。
4. 是普通女生平时真会穿出门的一身：干净、合身、好看但不刻意，像优衣库/淘宝的基础款——
   短袖、卫衣、针织开衫、牛仔裤、半裙、运动鞋、双肩包或斜挎小包都行。
   每次换着来，颜色不要总是白/米/浅蓝；
   **不要**默认写「白色宽松棉麻衬衫」「帆布托特包」「细银项链」这一套穿搭博主模板，也不要写得邋遢。
5. 不解释、不提场景、不加引号。

只输出这一句话。"""


def _plan_outfit(ch: dict[str, Any], caption: str, scenes: list[str]) -> str:
    """给这一组图定一套固定服装。定不出来就从人物设定里捞，再不行给个兜底。"""
    prompt = OUTFIT_PROMPT.format(
        appearance=(ch.get("appearance") or "（未填写）")[:300],
        caption=(caption or "")[:800],
        scenes="\n".join(f"- {x}" for x in (scenes or [])[:9]) or "（未提供）",
    )
    try:
        out = writer.chat([
            {"role": "system", "content": "你是服装搭配师，只输出一句服装描述。"},
            {"role": "user", "content": prompt},
        ], temperature=0.7, timeout=120)
        outfit = (out or "").strip().strip('"').strip("“”").replace("\n", " ")
        outfit = outfit[:160]
        if outfit:
            return outfit
    except Exception:  # noqa: BLE001 - 定不出来也要能出图
        pass
    # 兜底：人物设定里常写着「常穿宽松衬衫」这类，直接拿来用
    look = (ch.get("appearance") or "").strip()
    return f"日常休闲装（参考人物设定：{look[:60]}）" if look else "日常休闲装"

def _plan_scenes(ch: dict[str, Any], caption: str, want: int) -> list[str]:
    prompt = SCENE_PROMPT.format(
        who=ch.get("name") or "一个普通人",
        appearance=(ch.get("appearance") or "（未填写）")[:300],
        caption=caption[:1200],
        want=want,
        face_rule=_face_rule(want),
        views="\n".join(f"  · {k} —— {v}" for k, v in _VIEWS.items()),
    )
    scenes: list[str] = []
    for _attempt in range(2):
        # 偶发 JSON 解析失败/返回条数不够时再试一次，别一下就退回兜底切句子
        try:
            raw = writer.chat([
                {"role": "system", "content": "你在帮人回忆手机相册里的日常照片，只写看得见的东西，只输出 JSON。"},
                {"role": "user", "content": prompt},
            ], json_mode=True, temperature=0.8, timeout=180)
            data = writer._extract_json(raw)
            if isinstance(data, dict):
                scenes = [t for t in (_scene_text(x) for x in (data.get("scenes") or [])) if t]
            if len(scenes) >= want:
                break
        except Exception:  # noqa: BLE001 - 模型挂了也要能出图
            continue
    if len(scenes) < want:
        # 兜底：拿文案里的句子当场景，再补几个通用日常画面
        parts = [p.strip() for p in re.split(r"[。！？\n]", caption) if len(p.strip()) >= 8]
        scenes += parts
        fillers = ["坐在窗边发呆，侧脸朝向窗外", "走在街上，背影往远处去",
                   "低头看手机，手边放着一杯喝的", "站在门口回头看镜头",
                   "俯拍桌面，手边是刚吃完的东西", "靠在墙边歇一会儿",
                   "在人群里往前走，被路人半遮", "抬手理了理头发"]
        scenes += fillers
    return scenes[:want]


# --------------------------------------------------------------------------
# 生成
# --------------------------------------------------------------------------

def run_generation(pid: int, *, hint: str = "", account: dict | None = None,
                   humanize: bool | None = None) -> dict[str, Any]:
    """跑一条图文：文案 → 画面 → 逐张出图。同步执行，调用方放线程里。"""
    if humanize is None:
        humanize = bool(db.get_setting("humanize_schedule", 1))
    post = get_post(pid)
    if not post:
        raise RuntimeError("记录不存在")
    if pid in _running:
        return {"skipped": True}
    ch = characters.get_character(post["character_id"])
    if not ch:
        _save(pid, status="failed", stage="failed", error="人物已被删除")
        return {"ok": False, "error": "人物已被删除"}

    want = max(MIN_IMAGES, min(int(post.get("want") or 3), MAX_IMAGES))
    _running.add(pid)
    images: list[dict[str, Any]] = list(post.get("images") or [])
    try:
        _save(pid, status="generating", error="")

        # 1) 文案
        caption = (post.get("caption") or "").strip()
        if not caption:
            _stage(pid, "正在写文案", "正在写文案…")
            caption = _write_caption(ch, want, hint or (post.get("style") or ""))
            if not caption:
                raise RuntimeError("模型没返回文案，可以自己填一段再重试")
            # 去 AI 味（短文案版：只删腔调、不动口语；失败保留原文）
            if humanize is not False:
                _log(pid, "去 AI 味改写中…")
                before = caption
                caption = writer.humanize_short(caption)
                _log(pid, "去 AI 味完成" if caption != before else "去 AI 味无改动，保留原文")
            _save(pid, caption=caption)
            _log(pid, f"文案已生成（{len(caption)} 字）")
        else:
            _log(pid, f"用你填的文案（{len(caption)} 字）")

        # 标题：取文案第一句，截 18 字，方便列表里认
        title = (post.get("title") or "").strip()
        if not title:
            first = re.split(r"[。！？\n]", caption.strip())[0][:18]
            _save(pid, title=first)

        # 2) 画面
        scenes = list(post.get("scenes") or [])
        if len(scenes) < want:
            _stage(pid, "正在拆分画面", "正在按文案拆分画面…")
            scenes = _plan_scenes(ch, caption, want)
            _save(pid, scenes=json.dumps(scenes, ensure_ascii=False))
            _log(pid, f"拆出 {len(scenes)} 个画面")

        # 2.5) 服装：同一组图必须穿同一套，否则四张图是四个人的衣柜
        outfit = (post.get("outfit") or "").strip()
        if not outfit:
            _stage(pid, "正在定服装", "正在为这一组图定一套固定服装…")
            outfit = _plan_outfit(ch, caption, scenes)
            _save(pid, outfit=outfit)
            _log(pid, f"整组服装统一为：{outfit[:60]}")

        # 3) 逐张生成
        have = len(images)
        for i in range(have, want):
            scene = scenes[i] if i < len(scenes) else f"日常场景，第 {i + 1} 个画面"
            _stage(pid, f"正在生成第 {i + 1}/{want} 张", f"第 {i + 1} 张：{scene[:50]}")
            try:
                meta = aigen.generate_scene(ch, scene, account=account,
                                            kind="inline", outfit=outfit,
                                            photo_style_name="snap",
                                            use_shot_table=False,
                                            size=aigen.SNAP_SIZE,
                                            return_meta=True)
            except Exception as exc:  # noqa: BLE001 - 单张失败不拖死整条
                _log(pid, f"第 {i + 1} 张失败：{type(exc).__name__}: {str(exc)[:120]}")
                continue
            if not isinstance(meta, dict):
                meta = {"url": meta}
            images.append({
                "url": meta.get("url") or "",
                "scene": scene,
                "outfit": outfit,
                "shot": meta.get("shot") or "",
                "action": meta.get("action") or "",
                "expression": meta.get("expression") or "",
                "used_reference": bool(meta.get("used_reference")),
            })
            _save(pid, images=json.dumps(images, ensure_ascii=False))
            _log(pid, f"第 {i + 1} 张完成")

        if not images:
            raise RuntimeError("一张都没生成出来，看日志里的失败原因（多半是生图服务的问题）")

        _save(pid, status="done", stage="done",
              images=json.dumps(images, ensure_ascii=False),
              error="" if len(images) >= want else f"只生成了 {len(images)}/{want} 张")
        _log(pid, f"完成，共 {len(images)} 张")
        return {"ok": True, "id": pid, "images": len(images)}
    except Exception as exc:  # noqa: BLE001
        _save(pid, status="failed", stage="failed",
              error=f"{type(exc).__name__}: {str(exc)[:200]}",
              images=json.dumps(images, ensure_ascii=False))
        _log(pid, f"失败：{type(exc).__name__}: {str(exc)[:160]}")
        return {"ok": False, "error": str(exc)}
    finally:
        _running.discard(pid)


def regen_image(pid: int, index: int, *, account: dict | None = None,
                extra: str = "") -> dict[str, Any]:
    """重生成其中一张。

    extra：用户写的额外要求（"加个咖啡杯""换成侧面""光线再暗一点"）。
    只对这一次生效——**不写进 scene**，否则下次再换一张会把上次的要求带进去，
    越换越跑偏。额外要求记在图片的 extra 字段里，界面上能看到这张是怎么来的。

    服装跟着整条的 outfit 走，换图不会换衣服。
    """
    # 一次只换一张：换一张要 50 秒，这期间再点别的图，两个请求会各拿一份旧快照，
    # 后写回的那个把先换好的图覆盖掉（用户看到的就是「上一张又变回去了」）。
    if pid in _regen_busy or pid in _running:
        raise RuntimeError("这条记录正在出图，等这一张出来再换下一张")
    _regen_busy.add(pid)
    try:
        post = get_post(pid)          # 在锁内重新读，拿最新的 images
        if not post:
            raise RuntimeError("记录不存在")
        ch = characters.get_character(post["character_id"])
        if not ch:
            raise RuntimeError("人物已被删除")
        images = list(post.get("images") or [])
        if not (0 <= index < len(images)):
            raise RuntimeError("这张图不存在")
        scenes = list(post.get("scenes") or [])
        base_scene = images[index].get("scene") or (scenes[index] if index < len(scenes) else "日常场景")
        prompt_scene = base_scene
        extra = (extra or "").strip()[:200]
        if extra:
            # 放在场景后面、明确标成「额外要求优先」，模型才知道要改这个
            prompt_scene = f"{base_scene}\n额外要求（优先满足）：{extra}"
        outfit = (post.get("outfit") or "").strip()
        if not outfit:
            # 老记录没有 outfit（这个字段是后加的），换图时补定一套并落到记录上，
            # 这样这条记录以后再换图都穿同一套
            outfit = _plan_outfit(ch, post.get("caption") or "", scenes)
            _save(pid, outfit=outfit)
            _log(pid, f"整组服装统一为：{outfit[:60]}")

        meta = aigen.generate_scene(ch, prompt_scene, account=account, kind="inline",
                                    outfit=outfit, photo_style_name="snap",
                                    use_shot_table=False,
                                    size=aigen.SNAP_SIZE,
                                    return_meta=True)
        if not isinstance(meta, dict):
            meta = {"url": meta}
        images[index] = {
            "url": meta.get("url") or "",
            "scene": base_scene,          # 原场景保持不变
            "outfit": outfit,             # 服装跟着整条走
            "extra": extra,               # 这次提的要求，留痕
            "shot": meta.get("shot") or "",
            "action": meta.get("action") or "",
            "expression": meta.get("expression") or "",
            "used_reference": bool(meta.get("used_reference")),
        }
        _save(pid, images=json.dumps(images, ensure_ascii=False))
        _log(pid, f"第 {index + 1} 张已重生成" + (f"（要求：{extra[:30]}）" if extra else ""))
        return images[index]
    finally:
        _regen_busy.discard(pid)
