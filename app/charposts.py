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


def _write_caption(ch: dict[str, Any], want: int, hint: str = "") -> str:
    who = ch.get("name") or "一个普通人"
    prompt = CAPTION_PROMPT.format(
        who=who,
        appearance=(ch.get("appearance") or "（未填写）")[:300],
        scene_hint=(ch.get("scene_hint") or "（未填写）")[:120],
        want=want,
        hint=(f"这次的题材方向：{hint}" if hint else "题材自定，写日常里的一件小事。"),
    )
    out = writer.chat([
        {"role": "system", "content": "你是中文社交媒体文案写手，只输出文案正文。"},
        {"role": "user", "content": prompt},
    ], temperature=0.9, timeout=180)
    return (out or "").strip().strip('"').strip("“”")


SCENE_PROMPT = """下面是一段要配图的文案，和它固定的人物。

人物：{who}
人物设定：{appearance}

文案：
{caption}

请把它拆成 {want} 个**用手机随手能拍出来的画面**，按时间顺序推进。

每个画面用一句话写清：**视角 + 在哪在做什么 + 表情**，句尾用「表情：…」标出来。
1. 视角只从这四种里选，写在句子最前面：**手机自拍 / 对镜自拍 / 朋友在旁边抓拍 / 走路时顺手拍**。
   例：`手机自拍：站在天桥栏杆边抬头看晚霞。表情：低头笑出声，眼睛眯起来。`
2. {want} 个画面之间视角尽量不要重复（一张自拍、一张抓拍、一张对镜这样错开）。
3. 动作要简单自然：站着、坐着、走着、低头看手机、端着杯子、抬头看天。
   **不要写复杂动作**：多人互动、弯腰、跳跃、复杂手势、递东西、整理衣物。
4. **表情跟着文案的情绪走——该什么表情就什么表情，不要一律是笑**：
   - 先看这一段文案是什么情绪：开心、疲惫、走神、有点烦、专注、被逗笑……
   - 照着这个情绪写具体的脸部细节：
     · 真的开心才笑，比如「低头笑出声，眼睛眯起来」「咧嘴笑，露出牙齿」
     · 累了、发呆就是没表情但自然，比如「眼神落在远处，嘴角松着」「眼皮都快抬不起来」
     · 专注或有点烦就皱着，比如「眉头微皱，嘴唇抿着」
   - 同一组 {want} 张之间，表情要随当时的场景变化，不要三张一个样
   - **不要为了好看硬塞笑脸**；也不要写「表情放松」「表情平静」这种看不出情绪的干巴巴说法
   - 用具体的脸部细节，不要写「开心」「幸福」「惬意」这类抽象词
5. 句子 25~45 字，不要编号、不要加「画面1」这种前缀。
6. 画面要像真实一天里随手拍下的一瞬——能看到一点点生活细节（塑料袋、杯子、路灯、伞）。

只输出 JSON：{{"scenes": ["……", "……"]}}"""


OUTFIT_PROMPT = """给下面这组照片定一套服装——同一条内容里的所有图都必须穿这一套。

人物设定：{appearance}
文案：{caption}
画面清单：
{scenes}

要求：
1. 一整套日常穿着：上衣、下装、鞋、随身配饰（包/帽/首饰），写清颜色和材质。
2. 必须符合文案里的季节、地点、天气（夏天海边就别写羽绒服）。
3. 一句话，60 字以内。**直接写穿着本身**，不要「她穿着一套…」这种开头，
   写成「白色宽松棉麻衬衫、浅蓝直筒牛仔裤、白色帆布鞋、米色布袋」这样。
4. 不解释、不提场景、不加引号。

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
    )
    scenes: list[str] = []
    for _attempt in range(2):
        # 偶发 JSON 解析失败/返回条数不够时再试一次，别一下就退回兜底切句子
        try:
            raw = writer.chat([
                {"role": "system", "content": "你是摄影指导，擅长把文案拆成可拍摄的画面清单，只输出 JSON。"},
                {"role": "user", "content": prompt},
            ], json_mode=True, temperature=0.8, timeout=180)
            data = writer._extract_json(raw)
            if isinstance(data, dict):
                scenes = [str(s).strip() for s in (data.get("scenes") or []) if str(s).strip()]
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
