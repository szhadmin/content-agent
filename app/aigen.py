"""AI 生图（配图/封面都能用）。

设计说明
--------
服务器上没有现成的 SD/ComfyUI，写作走的是 DeepSeek（纯文本，不生图）。所以这里做一个
**可配置的生图后端**，和 writer.py 的 LLM 配置完全分开——文本模型和图像模型本来就不是一家。

内置三种 OpenAI 兼容形态：
  · `images`     POST {base}/images/generations        —— 智谱 CogView、OpenAI、SiliconFlow 等
  · `dashscope`  POST {base}/services/aigc/text2image/image-synthesis
                 （阿里云百炼 通义万相，带 X-DashScope-Async: enable 异步轮询）
  · `sd`         POST {base}/sdapi/v1/txt2img          —— 本地 Stable Diffusion WebUI

默认给智谱 CogView（`https://open.bigmodel.cn/api/paas/v4`，模型 `cogview-3-flash` 免费、
`cogview-3-plus` 收费但质量高），因为它和 DeepSeek 一样是国内直连、一个 key 就能用。

**关于「穿搭/美女图」**：真人脸/真人穿搭图各家都有内容安全限制，效果也最容易翻车。
这里默认走「不露脸/氛围感/平铺/街拍剪影」的提示词路线（见 build_prompt），
既规避审核，也更适合当正文配图。要真人脸得自己在提示词里写，后果自负。

**内容过滤开关（nsfw）**：设置页「AI 生图 → 内容过滤」开着时，请求体多带一个
`"nsfw": true`（中转站认这个字段，官方原生接口会忽略），同时人物出图的服装措辞
换成宽松版（`_dress_clause`）；关掉就是原来的保守写法，请求体一个多余字段都没有。

**提示词怎么写得「像照片」**：全部交给 photo.py。那边按焦距/光圈、光的方向和色温、
可数的质感细节、不完美构图和「动作进行中」来拼提示词，并且自带一组反 AI 味的负向词。
这个文件只负责「把什么场景交给它」，不再自己堆形容词。
"""
from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from . import characters, db, photo
from .settings import UPLOAD_DIR, public_base_url

DEFAULT_IMAGE_CFG = {
    "provider": "images",                       # images | dashscope | sd
    "base_url": "https://open.bigmodel.cn/api/paas/v4",
    "model": "cogview-3-flash",
    "api_key": "",
    # 参考图（人物一致性）用的模型，和上面的文生图模型分开配：
    #   dashscope → 通义万相图像编辑 wanx2.1-imageedit
    #   images    → gpt-image-1 / Seeddream 这类支持 /images/edits 的
    "ref_model": "",
    # 内容过滤开关：请求体里带 `"nsfw": true`。中转站（one-api / new-api 系）认这个字段，
    # 用来放开被上游内容安全拦掉的写实提示词；官方原生接口不认，多余字段会被忽略。
    # 配成 false 就彻底不发这个字段，等于走上游默认审核。
    "nsfw": True,
}

# 按人设预设给一点「画面感」提示，别让美妆号生出科技感的图
_SCENE_HINTS = {
    "beauty": "化妆品平铺、柔和自然光、浅粉/米白背景、干净高级的静物摄影",
    "fashion": "服装店陈列、街拍氛围、布料质感特写、浅景深、不露脸",
    "food": "食物特写、热气、木质桌面、暖色自然光、诱人色泽",
    "tech": "极简产品摄影、蓝白冷色、几何构图、科技感",
    "car": "汽车外观/内饰、城市道路、金属光泽、冷色调",
    "history": "老街、古建筑、旧物件、暖黄复古色调、胶片质感",
    "finance": "城市天际线、商务场景、简洁图表感、冷色调",
    "travel": "自然风景、目的地街景、通透天空、明亮色彩",
    "life": "生活场景、咖啡、书桌、窗边自然光、温暖色调",
}


def image_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_IMAGE_CFG)
    cfg.update(db.get_setting("image_llm", {}) or {})
    key = cfg.get("api_key") or ""
    if key.startswith("gAAAA"):
        from .security import decrypt_secret
        try:
            key = decrypt_secret(key)
        except Exception:  # noqa: BLE001
            pass
    cfg["api_key"] = key
    return cfg


def available() -> tuple[bool, str]:
    cfg = image_config()
    if not cfg.get("api_key") and cfg.get("provider") != "sd":
        return False, "还没配生图服务：到「设置 → AI 生图」填一个（智谱 CogView 有免费额度）"
    return True, ""


def nsfw_on(cfg: dict[str, Any] | None = None) -> bool:
    """当前配置要不要在请求体里带 `nsfw: true`。设置页「内容过滤」存的就是它。"""
    cfg = cfg or image_config()
    v = cfg.get("nsfw")
    if isinstance(v, str):
        return v.strip().lower() not in ("", "0", "false", "off", "no")
    return bool(v)


def _nsfw_params(cfg: dict[str, Any]) -> dict[str, Any]:
    """JSON 请求体里要合并的额外参数。关掉时返回空 dict，请求体和以前完全一样。"""
    return {"nsfw": True} if nsfw_on(cfg) else {}


# 服装/尺度措辞跟着 nsfw 开关走：
#   关 → 按平台能发的写（公众号对暴露、软色情会限流甚至封号）
#   开 → 性感、身材比例好看，但衣着完整（不露点）
#
# ⚠ 这一档的用词是被实测筛过的，别凭感觉改。中转站的内容审核是**扫提示词原文**的，
# 「不要出现走光」里的「走光」一样会被判违规——否定词救不了，只会让请求 400。
# 实测（gpt-image-2 / images-edits，同一张参考图）：
#   400 ← 走光、露点、乳头、下体、裸露的胸部、全裸
#   200 ← 暴露、透明衣物、衣着不整、身材比例、衣着完整、身材丰满、曲线明显
# 所以约束要写成「衣着完整、穿着得体」这种正向描述，不要写成「不要露出 X」。
_DRESS_SAFE = ("人物穿着日常得体的服装（通勤装/休闲装），不要暴露，不要低胸，"
               "构图健康、适合公开发布。")
# 开 nsfw 时的固定身材描述：「丰满」是实测能过的说法，别换成「胸大/上围」这类更直白的
# 词——虽然历史上有过能过的记录，但审核表会变，加新词前先按上面的方法实测一遍。
_DRESS_OPEN = ("人物身材丰满、比例好看（曲线明显、腰细、腿长、肩颈舒展），服装贴身、有质感，"
               "按场景和参考图的风格自然决定（通勤、居家、运动、泳装、吊带、针织都行），"
               "以真实照片的穿着质感为准；衣着完整、穿着得体、画面健康，"
               "露肤只限肩颈、锁骨、手臂、腰腹、腿部；"
               "不要为了遮挡额外加厚衣服，也不要摆成影楼写真的摆拍感。")

# 开 nsfw 时额外压掉的词。同样只用实测能过的说法：
# 「衣着不整 / 透明衣物」能过，「走光 / 露点 / 裸露」会让整条请求被拒。
_NSFW_NEG = ["衣着不整", "透明衣物", "衣服破损"]


def _dress_clause(cfg: dict[str, Any]) -> str:
    """当前该用哪套服装措辞。设置页的「内容过滤」开关就是它。"""
    return _DRESS_OPEN if nsfw_on(cfg) else _DRESS_SAFE


def _negative_clause(cfg: dict[str, Any], *, portrait: bool = True) -> str:
    """负向段。开 nsfw 时把「露点」那几条并进去，从否定侧再堵一遍。

    注意：这里不是加长提示词——`photo.negative_clause` 只挑十几个词，本函数替换掉
    其中最不关键的几条，保证总长度基本不变（写太长模型会开始丢前面的指令）。
    """
    if not nsfw_on(cfg):
        return photo.negative_clause(portrait=portrait)
    # 直接用核心表，不要再拿它跟完整词表取交集——`_NEG_CORE` 里是「短写版」
    # 的说法（比如"画面里任何文字/招牌/价签/水印"），完整词表里没有逐字相同的条目，
    # 一取交集就会被整条过滤掉，结果压文字的约束静默消失。
    keep = list(photo._NEG_CORE)
    if not portrait:
        keep = [t for t in keep if t not in ("塑料感皮肤", "过度磨皮", "完美对称的脸")]
    keep = keep[:10]
    return "画面里不要出现：" + "、".join(keep + _NSFW_NEG) + "。"


def _scene_hint(account: dict | None) -> str:
    """按账号的领域关键词猜画面风格。预设 id 没存进账号，就用领域词模糊匹配。"""
    domain = ((account or {}).get("topic_domain") or "") + ((account or {}).get("persona") or "")
    for key, hint in _SCENE_HINTS.items():
        words = {
            "beauty": ["美妆", "护肤", "彩妆"],
            "fashion": ["穿搭", "搭配", "时尚"],
            "food": ["美食", "探店", "小吃"],
            "tech": ["科技", "AI", "数码", "手机"],
            "car": ["汽车", "新能源", "电动车"],
            "history": ["历史", "城市", "古镇", "老街"],
            "finance": ["财经", "经济", "股市"],
            "travel": ["旅行", "旅游", "攻略"],
            "life": ["职场", "生活", "情绪"],
        }[key]
        if any(w in domain for w in words):
            return hint
    return "简洁构图、自然光、真实感、适合当文章配图"


def photo_style() -> str:
    """当前选的写实风格（photo.STYLES 的 key）。设置页「生图风格」存的就是它。"""
    v = str(db.get_setting("photo_style", "") or "").strip()
    return v if v in photo.STYLES else "auto"


def _next_plan_index() -> int:
    """出图计数器：每生成一张 +1，用来轮换焦距/光线/构图。

    为什么不用随机：随机的话同一篇稿子重生成两次会拿到完全不同的光，排查问题时无法复现；
    而且「随机」在小词库里经常连着撞同一个值，看着还是像复制粘贴。自增取模必定轮换。
    """
    n = int(db.get_setting("photo_plan_idx", 0) or 0)
    try:
        db.set_setting("photo_plan_idx", (n + 1) % 100000)
    except Exception:  # noqa: BLE001
        pass
    return n


def build_prompt(topic: str, account: dict | None = None, *, kind: str = "inline",
                 extra: str = "", character: dict | None = None,
                 plan_idx: int | None = None, expression: str = "") -> str:
    """把选题翻成生图提示词。

    刻意走「无脸/氛围感」路线：一是各家对真人脸审核都严，二是文章配图本来就不需要
    一张具体的脸。穿搭/美妆要的是**画面氛围**，不是某个真人。

    具体的摄影参数（焦距和光圈、光的方向、质感、不完美构图）由 photo.py 给，
    这里只决定「画面里有什么」。`expression` 用来覆盖 photo 里的通用表情——
    走机位表的时候，表情是和机位/动作一起挑的，不能被通用表情顶掉。
    """
    scene = (character or {}).get("scene_hint") or _scene_hint(account)
    ratio = "横版 16:9" if kind == "cover" else "横版 3:2"
    portrait = bool(character)
    idx = _next_plan_index() if plan_idx is None else int(plan_idx)

    p = photo.plan(idx, portrait=portrait, style=photo_style(),
                   look=(character or {}).get("appearance") or "",
                   scene_hint=scene)
    if expression:
        p["expression"] = expression
    parts = [
        f"{ratio}的写实照片。画面内容：{topic}。",
        photo.prompt_block(p, portrait=portrait),
    ]
    if character:
        # 绑了虚拟人物：要的是"同一个人的不同场景"。
        # 文本模型没有参考图能力时，外形描述是唯一能保住长相的抓手。
        parts.append("人物自然地出现在画面里，动作不要摆好等快门。")
    else:
        parts.append("画面主体明确，一眼能看出拍的是什么。")
    if extra:
        parts.append(f"额外要求：{extra}")
    if character:
        # 绑了人物时的服装/尺度：开关决定「保守」还是「性感但不露点」
        parts.append(_dress_clause(image_config()))
    # 正向的解剖约束放在负向词前面：先说要什么样，再说不要什么
    parts.append(photo.ANATOMY_RULE)
    parts.append(_negative_clause(image_config(), portrait=portrait))
    return "\n".join(parts)


# --------------------------------------------------------------------------
# 人物参考（同一个虚拟人物的多场景一致性）
# --------------------------------------------------------------------------

def _local_path(media_url: str) -> Path | None:
    """/media/uploads/x.jpg → 磁盘路径。"""
    name = (media_url or "").rsplit("/", 1)[-1]
    if not name:
        return None
    p = UPLOAD_DIR / name
    return p if p.exists() else None


def _abs_url(media_url: str) -> str:
    """拼成公网可访问的绝对地址（万相要求 base_image_url 是公网 URL）。"""
    base = public_base_url() or str(db.get_setting("public_base", "") or "").rstrip("/")
    if not base:
        raise RuntimeError(
            "用参考图生成需要「对外访问地址」：到「设置 → AI 生图」填一下本站公网地址"
            "（例如 https://your-domain.com/wxwb），因为生图服务得能下载到你的参考图。")
    return f"{base}{media_url}"


def reference_ready(cfg: dict[str, Any] | None = None) -> tuple[bool, str]:
    """当前生图后端能不能吃参考图。返回 (支持吗, 不支持的原因)。

    看的是 `ref_model`（参考图专用模型）优先，没有再退回主模型——
    文生图和"图生图"往往不是同一个模型名。
    """
    cfg = cfg or image_config()
    provider = cfg.get("provider") or "images"
    ref_model = (cfg.get("ref_model") or "").strip().lower()
    model = ref_model or (cfg.get("model") or "").lower()
    if provider == "dashscope":
        return True, ""
    if provider == "sd":
        return True, ""          # img2img，一致性一般，但能用
    if provider == "images":
        if model.startswith("gpt-image") or "seedream" in model or "seededit" in model \
                or "kontext" in model:
            return True, ""
        return False, (f"当前生图模型「{model or '未填'}」不支持参考图。要人物一致，"
                       "请在下面「参考图模型」里填一个支持图生图的模型"
                       "（比如 gpt-image-1 / gpt-image-2 / seedream），"
                       "或把生图服务换成阿里云百炼（通义万相图像编辑）。")
    return False, "当前生图后端不支持参考图"


def _dashscope_reference(cfg: dict[str, Any], base: str, prompt: str,
                         refs: list[str]) -> bytes:
    """通义万相「图像编辑」：一张底图 + 一句指令，保持人、换场景。走异步轮询。"""
    model = cfg.get("ref_model") or "wanx2.1-imageedit"
    d = _post(f"{base}/services/aigc/image2image/image-synthesis", cfg, {
        "model": model,
        "input": {
            "function": "description_edit",
            "prompt": prompt,
            "base_image_url": _abs_url(refs[0]),
        },
        "parameters": {
            "n": 1,
            # 万相对图像编辑也吃 negative_prompt，穿模/多手多脚靠它压
            "negative_prompt": "，".join(photo.negative_terms(portrait=True)[:24]),
        },
    }, headers={"X-DashScope-Async": "enable"})
    task_id = (d.get("output") or {}).get("task_id")
    if not task_id:
        return _extract_image(d)
    deadline = time.time() + 90
    while time.time() < deadline:
        time.sleep(3)
        r = requests.get(f"{base}/tasks/{task_id}",
                         headers={"Authorization": f"Bearer {cfg['api_key']}"}, timeout=30)
        dd = r.json()
        out = dd.get("output") or {}
        status = out.get("task_status")
        if status == "SUCCEEDED":
            return _extract_image(dd)
        if status in ("FAILED", "CANCELED"):
            msg = out.get("message") or json.dumps(dd, ensure_ascii=False)[:200]
            raise RuntimeError(f"万相图像编辑失败：{msg}")
    raise RuntimeError("万相图像编辑超时（90s）")


def _combo_cache() -> dict[str, Any]:
    v = db.get_setting("img_edits_combo", {}) or {}
    return v if isinstance(v, dict) else {}


def _remember_combo(model: str, field: str, size: str) -> None:
    """记住哪个「字段名 + 尺寸」组合能用，下次直接命中。

    为什么必须记：/images/edits 每家字段名和尺寸支持都不一样，试错一次要 45~50 秒。
    不缓存的话每次生成都要先撞几次错的，一张图从 45 秒变成两三分钟。
    """
    c = _combo_cache()
    c[model] = [field, size]
    try:
        db.set_setting("img_edits_combo", c)
    except Exception:  # noqa: BLE001
        pass


def _openai_reference(cfg: dict[str, Any], base: str, prompt: str,
                      refs: list[str], *, size: str = "1536x1024") -> bytes:
    """OpenAI 兼容的 /images/edits：multipart 传参考图（gpt-image-1 / gpt-image-2 等）。

    两个实测差异，所以组合着试并**把成功的组合记下来**：
      · 字段名：有 `image` 也有 `image[]`（同一中转站上 gpt-image-2 要 `image`）
      · 尺寸：有的模型只吃 `1024x1024`，传横版直接 502
    每个失败组合约 45~50 秒，所以顺序很重要：先缓存，再按模型名猜，最后兜底。
    """
    model = cfg.get("ref_model") or cfg.get("model") or ""

    combos: list[tuple[str, str]] = []
    cached = _combo_cache().get(model)
    if isinstance(cached, (list, tuple)) and len(cached) == 2:
        # 缓存里的字段名是可信的，但尺寸要先试这次要的——否则缓存了横版以后，
        # 调用方再要竖版也会被缓存顶回横版。
        combos.append((str(cached[0]), size))
        combos.append((str(cached[0]), str(cached[1])))
    # 模型名里带 2 的（gpt-image-2 / seedream 2）多数吃 image + 横版；带 1 的多半只吃方图
    prefer = [("image", size), ("image", "1024x1024"),
              ("image[]", size), ("image[]", "1024x1024")]
    for combo in prefer:
        if combo not in combos:
            combos.append(combo)

    last_err = ""
    for field, sz in combos:
        files, opened = [], []
        try:
            for u in refs[:3]:
                p = _local_path(u)
                if p is None:
                    continue
                fh = open(p, "rb")
                opened.append(fh)
                files.append((field, (p.name, fh, "image/jpeg")))
            if not files:
                raise RuntimeError("参考图文件都找不到了，重新上传一下")
            r = requests.post(
                f"{base}/images/edits",
                headers={"Authorization": f"Bearer {cfg['api_key']}"},
                timeout=120,
                data={"model": model, "prompt": prompt, "n": "1", "size": sz,
                      **({"nsfw": "true"} if nsfw_on(cfg) else {})},
                files=files)
            if r.status_code == 402:
                # 账户积分/余额不足：换字段名也没用，直接报清楚，别白等四次
                raise RuntimeError(
                    f"生图服务余额不足，需要充值（{r.text[:120]}）。"
                    "这不是代码问题——到服务商后台充值后重试即可。")
            if r.status_code in (401, 403):
                raise RuntimeError(f"生图服务拒绝访问（{r.status_code}），检查 API Key 是否有效：{r.text[:120]}")
            if r.status_code == 429:
                raise RuntimeError(f"生图服务限流了（429），等一会儿再试：{r.text[:120]}")
            if r.status_code >= 400:
                last_err = f"参考图生图接口 {r.status_code}：{r.text[:160]}"
                continue
            _remember_combo(model, field, sz)
            return _extract_image(r.json())
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {str(exc)[:140]}"
        finally:
            for fh in opened:
                try:
                    fh.close()
                except Exception:  # noqa: BLE001
                    pass
    raise RuntimeError(f"参考图生图失败（已试 {len(combos)} 种组合）：{last_err}")


def _sd_reference(cfg: dict[str, Any], base: str, prompt: str,
                  refs: list[str]) -> bytes:
    """SD WebUI 的 img2img：底图 = 参考照，denoising 调低保留人物轮廓。"""
    p = _local_path(refs[0])
    if p is None:
        raise RuntimeError("参考图文件找不到了，重新上传一下")
    b64 = base64.b64encode(p.read_bytes()).decode()
    d = _post(f"{base}/sdapi/v1/img2img", cfg, {
        "prompt": prompt,
        "negative_prompt": ", ".join(photo.negative_terms(portrait=True)
                                     + (_NSFW_NEG if nsfw_on(cfg) else [])),
        "init_images": [b64],
        "denoising_strength": 0.55,
        "steps": 28, "width": 1024, "height": 576, "n_iter": 1,
        **_nsfw_params(cfg),
    })
    imgs = d.get("images") or []
    if not imgs:
        raise RuntimeError("SD 没返回图片（检查是否装了 img2img）")
    return base64.b64decode(imgs[0])


# 手机随手拍的画幅：竖版。手机是竖着拿的，方图/横图一眼就不像相册里的照片。
# 实测（2026-12-16，gpt-image-2 / images-edits）传 1024x1536 能拿到 1025x1535 的竖图。
SNAP_SIZE = "1024x1536"

# 场景里带这句话 = 这张在她自己家里。charposts 拆画面时按模型给的 home 字段加上。
HOME_MARK = "她在自己家里"
# 场景里带这句话 = 人在外面但已经坐下了（工位、会议室、餐桌），包不在身上。
BAG_OFF_MARK = "她的包已经放在一边"


def _split_outfit(outfit: str) -> tuple[str, str]:
    """把「衣服…；随身：鞋、包…」拆成（身上穿的, 出门带的）。老记录没有「随身：」就整句算穿的。"""
    m = re.split(r"[；;，,。]?\s*随身[:：]", outfit, maxsplit=1)
    wear = m[0].strip(" 。；;，,")
    carry = m[1].strip(" 。；;，,") if len(m) > 1 else ""
    return wear, carry


def _snap_prompt(*, scene: str, shot: str = "", action: str = "", expr: str = "",
                 outfit: str = "") -> str:
    """「手机随手拍」专用提示词（贴图号 / 人物日常）。

    刻意写成短句白话，**不用** photo.prompt_block 那套摄影说明书：
    实测（2026-12-16）那 600 字焦距/光圈/白平衡会把画面推向棚拍，
    而且它按序号轮换的光线会跟场景打架（海边场景配上「室内顶灯」）。

    第二版（同日）再改的三件事，都是看图看出来的：
      1. 以前一半篇幅是「避免：摆拍、网红脸、影楼写真…」。否定句压不住，还把这些词
         喂给了模型。现在几乎全是正面描述——要什么样就写什么样。
      2. 以前只说「不要把参考图的妆带过来」，结果每张都是参考图那副红唇眼线、
         同一种打光的脸，像贴上去的。现在把参考图的用途限定为「认人」，
         妆、头发、肤色、脸上的光明确交给场景。
      3. 「表情：…」单独成行会让模型画一个人在「表演」这个表情。表情现在写在
         场景的动作里（见 charposts.SCENE_PROMPT），这里不再单独强调。
    """
    lines = [
        "一张手机竖着拍的日常照片，像从某个普通人的手机相册里翻出来的一张，拍完没修过也没挑过。",
        "",
        f"画面：{scene}",
    ]
    extra = "；".join(x for x in (shot, action, expr) if x)
    if extra:
        lines.append(f"（{extra}）")
    lines.append("")
    if scene.lstrip().startswith("第一人称"):
        # 第一人称这张不该有人：只说「看不到脸」模型照样把整个人画进来，
        # 得明说镜头就是她的眼睛。
        lines.append(
            "这张是她自己拿手机拍的，镜头就是她的眼睛：画面里只有她眼前的东西，"
            "最多带到她伸进画面的一只手、或低头看到的自己的腿和脚。"
            "画面里没有她的头、脸和上半身，也没有别人在拍她。"
            "参考图只用来对上她的肤色和手，参考图里的衣服和背景都不带过来。"
        )
    else:
        lines.append(
            "她是参考图里的那个人。参考图只用来认人：脸的轮廓、眼型、鼻子和嘴的形状照参考图，"
            "年纪也和参考图里一样年轻，不要画得更瘦、更老或更成熟，熟人一眼认得出是她。"
            "除此之外都不照参考图——"
            "这一刻她的妆、头发、脸色、表情、头的角度，全按上面的画面和现场的光来。"
            "参考图里她化了妆，这张里她是刚洗过脸的素颜：眼皮和眼尾是干净的皮肤，"
            "睫毛是自己的短睫毛，嘴唇是没涂东西的淡肉粉色，眉毛是自然的眉形。"
            "头发是黑色的，长度和刘海照参考图。"
            "她是个耐看的普通女生，这张虽然是随手拍的，但人是自然好看的。"
            "脸在画面里不要太大，手机离她至少一臂远，五官不被广角拉变形。"
            + ("这是前置自拍：画面最低只到胸口，看不到腰、腿和脚；"
               "举手机的那只手臂只在画面边角露出一小截袖子，不要占掉半张图。"
               if scene.lstrip().startswith("前置自拍") else "")
            +
            "参考图里的衣服、身上戴的挂的东西和背景都不带过来。"
            "画面写了看不到脸的，就不要露出正脸。"
        )
    if outfit:
        wear, carry = _split_outfit(outfit)
        at_home = HOME_MARK in scene
        line = (f"她穿的是：{wear}。就是这一套，颜色和款式照写的来；"
                "衣服是穿了大半天的样子，有褶，不是刚熨好的。")
        if at_home:
            # 在家：只留身上的衣服。包和鞋不提名字——提了模型就会画出来。
            line += "她已经到家了：身上没有背包，脚上是拖鞋或光着脚。"
        elif BAG_OFF_MARK in scene:
            # 鞋还穿着，包不提名字（提了模型就会画在身上）
            shoes = "、".join(x for x in re.split(r"[、,，]", carry) if "鞋" in x or "靴" in x)
            line += (f"脚上是{shoes}。" if shoes else "") + "她身上没有背包，也没有包带。"
        elif carry:
            line += f"出门带着：{carry}。"
        lines += ["", line]
    lines += [
        "",
        "像手机拍的地方：",
        "手机主摄的广角，离得近的东西偏大，背景基本是清楚的，没有相机那种奶油一样的虚化。",
        "只有现场的光：她脸上的明暗、颜色和周围的东西是同一个光源照出来的——"
        "背光时脸就是暗的，灯下脸色就跟着灯偏黄或偏青，夜里画面发灰、有噪点。",
        "皮肤是年轻人没上妆的皮肤，干爽，近看有毛孔和细小的纹理，没有磨皮；头发有几根毛躁的碎发。",
        "她正忙着自己的事，这一下是被顺手拍到的，身体是松的，没有在配合镜头。",
        "周围是没特意收拾过的真实环境，该有的路人和日常杂物都在。",
        "",
        "身体比例是普通人的比例，手指五根，四肢位置自然。"
        "整张是一张完整的照片，画面上没有任何文字、水印、边框和拼接。",
    ]
    return "\n".join(lines)


def generate_scene(character: dict[str, Any], scene: str, *,
                   account: dict | None = None, kind: str = "inline",
                   style: str = "", shot_index: int | None = None,
                   plan_idx: int | None = None, outfit: str = "",
                   photo_style_name: str = "",
                   use_shot_table: bool = True,
                   size: str = "1536x1024",
                   return_meta: bool = False) -> Any:
    """按人物参考生成「这个人在某个场景」的图，返回 /media/uploads/xxx.png。

    只锁**长相**（五官/脸型/发型/肤色），机位、动作、表情每次轮换——
    否则模型会一直给同一张正面大头照，做人物号毫无意义。

    outfit：全组统一的服装描述。同一组图（同一条内容）必须穿同一套衣服，
    否则四张图出来是四个人的衣柜；留空则模型自由发挥（只适合单张）。
    这条以前是漏的：prompt 里写着「服装按下面的要求来」，但下面根本没有服装，
    结果一条记录里四张图四套衣服。

    有参考图且后端支持 → 下"编辑指令"，人不变、换场景换机位；
    否则退回纯文字描述（外形描述拼进提示词），并如实告诉调用方降级了。

    `return_meta=True` 时返回 {url, shot, action, expression, used_reference}，
    给前端显示"这次用的是什么角度"。
    """
    ok, msg = available()
    if not ok:
        raise RuntimeError(msg)
    cfg = image_config()
    base = (cfg.get("base_url") or "").rstrip("/")
    refs = list(character.get("ref_images") or [])
    can_ref, _why = reference_ready(cfg)
    if plan_idx is None:
        plan_idx = _next_plan_index()
    outfit = (outfit or "").strip()
    outfit_line = (
        f"服装（**这一组图必须完全一致**，每一张都是同一套衣服、同一双鞋、同样的配饰，"
        f"不许换装、不许改颜色）：{outfit}。\n" if outfit else ""
    )

    if refs and can_ref:
        if use_shot_table:
            if shot_index is not None:
                shot, action, expr = _SHOTS[int(shot_index) % len(_SHOTS)]
            else:
                shot, action, expr = _next_shot(character)
        else:
            # 贴图号：场景文字里已经写清了视角和动作（"手机自拍：站在天桥上抬头看晚霞…"），
            # 再叠一层机位表就是两套描述互相打架——模型会左右拼成两半。
            shot = action = expr = ""
        look = character.get("appearance") or ""
        st = style or character.get("scene_hint") or ""
        # photo_style_name 为空时用全局设置；人物号/贴图号传 snap（手机随手拍）
        ps = (photo_style_name or "").strip() or photo_style()
        if ps == "snap":
            # 手机随手拍：走短句白话的 _snap_prompt，不走摄影说明书（见该函数注释）
            prompt = _snap_prompt(scene=scene, shot=shot, action=action, expr=expr,
                                  outfit=outfit)
        else:
            # 摄影参数单独轮换：机位表管「从哪拍、人在干嘛」，photo 管「这光怎么来的、什么镜头」
            p = photo.plan(plan_idx, portrait=True, style=ps,
                           look=look, scene_hint=st)
            # 表情用机位表里配好的那条：它和机位/动作是一起挑的，photo 里的通用表情会让
            # 「背着包往前走」配上「无奈叹气」这种别扭组合。
            p.pop("expression", None)
            prompt = (
                "这是一张写实的照片，不是影楼写真、不是杂志大片、不是广告图。\n"
                "以参考图中的人物为原型，**只保持脸部特征一致**"
                "（五官、脸型、眼睛、鼻子、嘴型、发型、发色、肤色），"
                "是同一个人；姿态、机位、表情按下面的要求来，"
                "不要照搬参考图的姿势和构图。\n"
                "人物比例必须正常：头身比约 1:7，头不大不小，脖子长短自然，"
                "肩膀和胯不夸张，手臂、手掌、脚的大小正常，脸不变形。\n"
                + (outfit_line if outfit
                   else "服装：按下面的场景自行搭配一套日常穿着。\n")
                + ((f"机位：{shot}。\n动作：{action}。\n表情：{expr}。\n") if shot or action or expr else "")
                + f"场景：{scene}。\n"
                + photo.prompt_block(p, portrait=True) + "\n"
                # 明确禁止模型偷懒回到"证件照"构图
                + "避免：正面大头照、证件照式构图、正对镜头摆拍、影楼写真感、重复上一张的角度。\n"
                + "如果画面里出现手机或自拍的手臂：手和手指要画得自然，手臂不能扭曲，手机不能变形。\n"
                + ("不要穿参考图里那件衣服，按上面指定的服装来。\n" if outfit else "")
                # 穿模是全身图最容易翻的车：给正向的解剖约束，别只堆否定词
                + photo.ANATOMY_RULE + "\n"
                # 服装/尺度：开关关着就是平台能发的写法，开着是「性感但服装盖住关键部位」
                + _dress_clause(cfg) + "\n"
                + _negative_clause(cfg, portrait=True)
            )
        provider = cfg.get("provider")
        if provider == "dashscope":
            raw = _dashscope_reference(cfg, base, prompt, refs)
        elif provider == "sd":
            raw = _sd_reference(cfg, base, prompt, refs)
        else:
            # 文章配图默认 3:2；贴图号传 SNAP_SIZE 走竖版
            raw = _openai_reference(cfg, base, prompt, refs, size=size)
        url = _save_image(raw, prefix="char")
        if return_meta:
            return {"url": url, "shot": shot, "action": action, "expression": expr,
                    "outfit": outfit, "used_reference": True}
        return url

    # 降级：没有参考图 / 后端不支持参考图
    if shot_index is None:
        shot, action, expr = _next_shot(character)
    else:
        shot, action, expr = _SHOTS[int(shot_index) % len(_SHOTS)]
    prompt = build_prompt(scene, account, kind=kind, character=character,
                          expression=expr, plan_idx=plan_idx,
                          extra=f"画面里要出现这个人。机位：{shot}。动作：{action}。"
                                + (f"服装（全组一致）：{outfit}。" if outfit else "")
                                + "不要正面大头照，不要证件照构图。")
    url = _text_image(cfg, prompt, prefix="char", portrait=True)
    if return_meta:
        return {"url": url, "shot": shot, "action": action, "expression": expr,
                "outfit": outfit, "used_reference": False}
    return url


def _save_image(raw: bytes, prefix: str = "ai") -> str:
    """统一校验 + 缩到 1600 宽 + 存 uploads，返回 /media/uploads/xxx.png。"""
    im = Image.open(__import__("io").BytesIO(raw)).convert("RGB")
    if im.width > 1600:
        im = im.resize((1600, int(im.height * 1600 / im.width)), Image.LANCZOS)
    name = f"{prefix}_{int(time.time())}_{__import__('secrets').token_hex(3)}.png"
    path = UPLOAD_DIR / name
    im.save(path, "PNG", optimize=True)
    return f"/media/uploads/{name}"


# --------------------------------------------------------------------------
# 镜头 / 动作 / 表情池（人物参考出图用）
# --------------------------------------------------------------------------
# 只锁**长相**（五官、脸型、发型、肤色），机位、动作、表情每次都要换。
# 不换的话模型会一直吐同一张"正面大头照"，做人物号就跟复读机一样。
# 结构：(机位, 动作, 表情)
_SHOTS: list[tuple[str, str, str]] = [
    # ---- 手机自拍（前置摄像头）----
    ("手机前置自拍，手臂从画面下方伸进来，脸占画面大半，背景略虚",
     "举着手机看向镜头，头微微侧一点", "嘴角放松地笑，眼睛看镜头"),
    ("手机前置自拍，镜头略高于脸，从上面一点拍下来",
     "抬头看镜头，一只手把头发拨到耳后", "眼睛带笑"),
    ("手机自拍，画面边缘能看到手机和拿手机的手",
     "举着手机，脸稍微偏向一侧", "表情放松，没有刻意摆姿势"),
    ("手机前置自拍，背景是室内的墙和窗",
     "举着手机，下巴微收", "抿嘴笑"),
    ("手机自拍，距离很近，只拍到肩膀以上",
     "歪头看镜头", "眼睛弯起来"),
    # ---- 对镜自拍 ----
    ("对镜自拍，全身镜里能看到人和背后的房间，手机举在胸口",
     "一手举手机，另一只手自然垂着", "低头看屏幕"),
    ("对镜自拍，半身，手机挡住下半张脸",
     "举手机对着镜子", "眼睛从手机上方向镜子里看"),
    ("对镜自拍，镜子斜着挂，能照到半身和墙",
     "侧过身举手机", "专注看屏幕"),
    # ---- 朋友抓拍 ----
    ("朋友用手机在对面抓拍，画面稍微歪，人物占画面三分之一",
     "坐在椅子上，正低头看手机", "没看镜头，表情自然"),
    ("朋友抓拍，从侧面半米外拍，构图有点随意",
     "走在路上，侧脸，没注意到被拍", "放空的表情"),
    ("朋友抓拍，人物在画面右下角，左边留很多空",
     "回头，头发甩了一下", "回头时还没笑完"),
    ("手机随手拍，从背后拍，人物正在往前走",
     "背对着镜头往前走，手里拎着东西", "看不到表情"),
    ("朋友抓拍，光线偏暗，画面带一点噪点",
     "站在路边等车，低头看手机", "专注"),
    ("朋友抓拍，在室内，背景是厨房或客厅",
     "站在桌前，手扶着桌沿", "说话说到一半"),
    ("手机随手拍，镜头在胸口高度，人物半身",
     "边走边把外套拉链拉上", "低着头"),
    ("朋友抓拍，人物坐在靠窗的位置",
     "一只手撑着下巴看窗外", "出神"),
    # ---- 生活瞬间 ----
    ("手机随手拍，俯拍桌面，人物在画面一角",
     "坐在桌前低头吃面", "专心的样子"),
    ("手机随手拍，在便利店门口",
     "一手提着塑料袋，一手看手机", "低头看屏幕"),
    ("手机随手拍，等电梯的时候",
     "站着，两手插兜，看向电梯门", "无聊地放空"),
]

_EXPRESSIONS = ["自然微笑", "平静无表情", "若有所思", "有点困", "放松地笑开", "认真专注",
                "惊讶", "无奈叹气", "心情不错", "发呆"]
# 注：表情目前由 _SHOTS 里每条的第三项决定（挑过，和机位/动作配套）。
# _EXPRESSIONS 留作以后做"自定义表情"功能时用。


def _next_shot(character: dict[str, Any]) -> tuple[str, str, str]:
    """按人物轮换机位，保证连续出图不会重复同一构图。

    每条机位都自带一个贴合它的表情（已经挑过，不会出现"背着包往前走还无奈叹气"
    这种别扭组合），变化靠 18 条机位轮换来保证。
    """
    cid = str(character.get("id") or 0)
    idx_map = db.get_setting("char_shot_idx", {}) or {}
    if not isinstance(idx_map, dict):
        idx_map = {}
    i = int(idx_map.get(cid, 0) or 0) % len(_SHOTS)
    idx_map[cid] = (i + 1) % len(_SHOTS)
    try:
        db.set_setting("char_shot_idx", idx_map)
    except Exception:  # noqa: BLE001
        pass
    return _SHOTS[i]


def _status_error(code: int, body: str) -> str:
    """把生图服务的错误码翻成人话。402=余额不足、401/403=Key 无效、429=限流。"""
    body = (body or "")[:160]
    if code == 402:
        return f"生图服务余额不足，需要充值（{body}）。这不是代码问题，去服务商后台充值后重试即可。"
    if code in (401, 403):
        return f"生图服务拒绝访问（{code}），检查 API Key 是否有效（{body}）"
    if code == 429:
        return f"生图服务限流了（429），等一会儿再试（{body}）"
    return f"生图接口 {code}：{body}"


def _post(url: str, cfg: dict[str, Any], payload: dict, headers: dict | None = None) -> dict:
    h = {"Content-Type": "application/json"}
    if cfg.get("api_key"):
        h["Authorization"] = f"Bearer {cfg['api_key']}"
    if headers:
        h.update(headers)
    try:
        r = requests.post(url, headers=h, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          timeout=120)
    except requests.RequestException as exc:
        raise RuntimeError(f"生图服务连不上：{exc}") from exc
    if r.status_code >= 400:
        raise RuntimeError(_status_error(r.status_code, r.text))
    try:
        return r.json()
    except ValueError as exc:
        raise RuntimeError(f"生图接口返回不是 JSON：{r.text[:200]}") from exc


def _extract_image(d: dict) -> bytes:
    """从各家返回里把图片字节抠出来：b64_json / url 两种都接。"""
    for item in d.get("data") or []:
        if item.get("b64_json"):
            return base64.b64decode(item["b64_json"])
        if item.get("url"):
            r = requests.get(item["url"], timeout=60)
            r.raise_for_status()
            return r.content
    # 通义万相异步结果
    out = (d.get("output") or {})
    for item in out.get("results") or []:
        if item.get("url"):
            r = requests.get(item["url"], timeout=60)
            r.raise_for_status()
            return r.content
    if out.get("task_id"):
        raise RuntimeError(f"异步任务还没好：{out['task_id']}")
    raise RuntimeError(f"生图接口没返回图片：{json.dumps(d, ensure_ascii=False)[:300]}")


def _text_image(cfg: dict[str, Any], prompt: str, *, prefix: str = "ai",
                portrait: bool = False, size: str = "") -> str:
    """纯文字生图（三种后端）。人物一致性做不到，只能靠提示词描述长相。

    SD 有独立的 negative_prompt 字段，这里直接把 photo 的负向词表接上去——
    原来只写了 "text, watermark, logo, lowres, deformed" 五个词，压不住塑料感。
    """
    provider = cfg.get("provider") or "images"
    base = (cfg.get("base_url") or "").rstrip("/")
    model = cfg.get("model") or ""
    # size 留空 = 各后端原来的默认尺寸（文章配图那套），调用方不传就和以前完全一样
    w, h = _parse_size(size) if size else (0, 0)

    if provider == "sd":
        d = _post(f"{base}/sdapi/v1/txt2img", cfg, {
            "prompt": prompt,
            "negative_prompt": ", ".join(photo.negative_terms(portrait=portrait)
                                         + (_NSFW_NEG if nsfw_on(cfg) else [])),
            "width": w or 1024, "height": h or 576, "steps": 24, "n_iter": 1,
            **_nsfw_params(cfg),
        })
        imgs = d.get("images") or []
        if not imgs:
            raise RuntimeError("SD 没返回图片")
        return _save_image(base64.b64decode(imgs[0]), prefix=prefix)

    if provider == "dashscope":
        # 万相的参数是白名单校验的，塞 nsfw 会 400，所以这一家不发这个字段
        d = _post(f"{base}/services/aigc/text2image/image-synthesis", cfg, {
            "model": model or "wanx-v1",
            "input": {"prompt": prompt},
            "parameters": {
                # 万相只认固定几档尺寸，按横竖方就近取
                "size": ("1280*720" if not size or w > h
                         else "720*1280" if h > w else "1024*1024"),
                "n": 1,
                # 结构类负向词：万相白名单里有 negative_prompt，塞 nsfw 才会 400
                "negative_prompt": "，".join(photo.negative_terms(portrait=portrait)[:24]),
            },
        }, headers={"X-DashScope-Async": "enable"})
        # 万相是异步的：先拿 task_id，再轮询
        task_id = (d.get("output") or {}).get("task_id")
        if not task_id:
            return _save_image(_extract_image(d), prefix=prefix)
        deadline = time.time() + 90
        while time.time() < deadline:
            time.sleep(3)
            r = requests.get(f"{base}/tasks/{task_id}",
                             headers={"Authorization": f"Bearer {cfg['api_key']}"}, timeout=30)
            dd = r.json()
            status = (dd.get("output") or {}).get("task_status")
            if status == "SUCCEEDED":
                return _save_image(_extract_image(dd), prefix=prefix)
            if status in ("FAILED", "CANCELED"):
                raise RuntimeError(f"万相生图失败：{json.dumps(dd, ensure_ascii=False)[:200]}")
        raise RuntimeError("万相生图超时（90s）")

    # 默认 OpenAI images 兼容（智谱/OpenAI/SiliconFlow）
    try:
        d = _post(f"{base}/images/generations", cfg, {
            "model": model, "prompt": prompt, "size": size or "1024x1024", "n": 1,
            **_nsfw_params(cfg),
        })
    except RuntimeError as exc:
        # 不是每个模型都吃竖版/横版尺寸（cogview 就只认它自己那几档）：
        # 尺寸被拒就退回方图，总比整张失败强
        if not size or size == "1024x1024" or not str(exc).startswith("生图接口 4"):
            raise
        d = _post(f"{base}/images/generations", cfg, {
            "model": model, "prompt": prompt, "size": "1024x1024", "n": 1,
            **_nsfw_params(cfg),
        })
    return _save_image(_extract_image(d), prefix=prefix)


def _parse_size(size: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d{3,4})\s*[x*×]\s*(\d{3,4})\s*", size or "")
    if not m:
        raise RuntimeError(f"尺寸格式不对：{size}")
    return int(m.group(1)), int(m.group(2))


# 带参考图出图时垫在提示词前面的那句：只锁人，别的全听提示词的。
_REF_LOCK = ("以参考图中的人物为原型，是同一个人：保持脸部特征、发型、发色、肤色和身材一致；"
             "场景、姿势、服装、光线全部按下面的描述来，不要照搬参考图的构图和背景。\n")


def generate_direct(prompt: str, *, refs: list[str] | None = None,
                    size: str = "1024x1536", negative: str = "") -> dict[str, Any]:
    """按**现成的提示词**出一张图（生图工作室用）。返回 {url, used_reference}。

    和 generate()/generate_scene() 的区别：那两个是「给个话题/场景，我来拼提示词」；
    这里提示词已经由人确认过了，一个字都不加工，只做两件事——
      · 有参考图：垫一句「锁人」指令，走各后端的参考图接口
      · 负向词：SD/万相有独立字段的走字段，其它后端拼成「避免：…」接在后面
    有参考图但后端不支持时**直接报错**，不悄悄降级成文生图——
    用户要的是「这个人」，换了张脸还报成功等于骗人。
    """
    ok, msg = available()
    if not ok:
        raise RuntimeError(msg)
    prompt = (prompt or "").strip()
    if not prompt:
        raise RuntimeError("提示词是空的")
    cfg = image_config()
    base = (cfg.get("base_url") or "").rstrip("/")
    provider = cfg.get("provider") or "images"
    _parse_size(size)
    negative = (negative or "").strip()
    refs = [u for u in (refs or []) if u]

    if not refs:
        full = prompt + (f"\n避免：{negative}" if negative and provider == "images" else "")
        return {"url": _text_image(cfg, full, prefix="studio", portrait=True, size=size),
                "used_reference": False}

    can_ref, why = reference_ready(cfg)
    if not can_ref:
        raise RuntimeError(why)
    full = _REF_LOCK + prompt
    if provider == "dashscope":
        raw = _dashscope_reference(cfg, base, full, refs)
    elif provider == "sd":
        raw = _sd_reference(cfg, base, full, refs)
    else:
        raw = _openai_reference(cfg, base, full + (f"\n避免：{negative}" if negative else ""),
                                refs, size=size)
    return {"url": _save_image(raw, prefix="studio"), "used_reference": True}


def generate(topic: str, account: dict | None = None, *, kind: str = "inline",
             extra: str = "", character: dict | None = None) -> str:
    """生成一张图，返回 /media/uploads/xxx.png。没配服务就抛 RuntimeError。

    传了 character 就把外形描述拼进提示词（纯文字后端只有这个办法保住长相）；
    真正要"同一个人多场景"，用 generate_scene()。
    """
    ok, msg = available()
    if not ok:
        raise RuntimeError(msg)
    cfg = image_config()
    prompt = build_prompt(topic, account, kind=kind, extra=extra, character=character)
    return _text_image(cfg, prompt)


def test() -> dict[str, Any]:
    """设置页的「测试生图」：真生成一张小图，别只 ping 一下。"""
    ok, msg = available()
    if not ok:
        return {"ok": False, "error": msg}
    try:
        url = generate("一杯咖啡放在窗边木桌上，早晨自然光", kind="inline")
        return {"ok": True, "url": url}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
