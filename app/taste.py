"""AI 味验收：用代码数硬指标，不靠模型自己说「我改好了」。

为什么单独做
------------
以前「去 AI 味」是让模型改一遍就算完，改没改掉没人查。模型很会说「已优化」，
但「然而」「值得注意的是」照样留着。这里把能数的都数出来：
超标就把**具体哪个词、几处**告诉模型，让它只修这些；最多返工两轮。

指标口径来自用户在 WorkBuddy 定时任务里用的那套「去 AI 味」规则（六类）：
  A 意义膨胀      标志着 / 折射出 / 引发广泛关注 …            → 0
  B 模糊归因      专家认为 / 业内人士 / 据了解 …              → 0
  C 替读者规定认知 你以为…其实 / 有没有想过 …                  → 0
  D 公式句与匀速  「不是…而是」≤2；「不仅…更」0；≤8 字短句 ≥3；连续三句一样长
  E 机械连接词    此外 / 然而 / 因此 / 与此同时 …             → 合计 ≤2
  F 虚词          非常 / 极其 / 进一步 / 进行 …               → 合计 ≤3
另外两条和事实有关：
  · 字数落在区间内（跌破下限只能补具体事实，不许注水）
  · 改写后不许冒出初稿和事实材料里都没有的数字（改写最容易顺手「润色」数字）

⚠ 只查能确定的东西。「这段读着像不像 AI」这种主观判断不在这里做——
把所有句子切短、所有判断改软，会造出另一种模板感，比 AI 味更好认。
"""
from __future__ import annotations

import re
from typing import Any

from .checks import CJK, cjk_count, plain_text, structure_stats

INFLATE = ["标志着", "折射出", "反映出", "释放出", "奠定基础", "奠定了", "迈入新阶段",
           "引发广泛关注", "引发热议", "持续发酵", "值得警惕", "令人深思", "发人深省",
           "敲响警钟", "敲响了警钟"]
VAGUE = ["专家认为", "专家表示", "业内人士", "有分析指出", "有分析认为", "据了解",
         "有观点认为", "相关人士"]
PRESUME = ["你以为", "很多人以为", "你可能会觉得", "你可能觉得", "有没有想过", "你有没有"]
CONNECT = ["此外", "然而", "因此", "进而", "与此同时", "由此可见", "值得注意的是",
           "不难发现", "综上所述", "总而言之", "总的来说", "不可否认"]
FILLER = ["非常", "极其", "十分", "高度", "深刻", "充分", "进一步", "进行"]

MAX_CONNECT = 2
MAX_FILLER = 3
MAX_NOT_BUT = 2
MIN_SHORT = 3
BOLD_RANGE = (4, 9)        # 目标 5-8，留一点余量，别为差一处加粗再返工一轮

_NOT_BUT = re.compile(r"不是[^。！？!?\n]{1,40}?而是")
_NOT_ONLY = re.compile(r"不仅[^。！？!?\n]{1,40}?(?:更是|更|而且|还)")
_SENT_SPLIT = re.compile(r"[。！？!?；;\n]+")
_NUM = re.compile(r"\d+(?:\.\d+)?")


def body_of(markdown: str) -> str:
    """只留正文句子：去掉小标题、图片行、文末标签行，再去 markdown 符号。"""
    keep = []
    for line in (markdown or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!["):
            continue
        keep.append(line)
    return plain_text("\n".join(keep))


def sentences(markdown: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT.split(body_of(markdown)) if CJK.search(s)]


def _hits(text: str, words: list[str]) -> dict[str, int]:
    return {w: text.count(w) for w in words if text.count(w)}


def _fmt(hits: dict[str, int]) -> str:
    return "、".join(f"「{w}」×{n}" for w, n in hits.items())


def _uniform_runs(sents: list[str]) -> list[str]:
    """连续三句字数差 <5 的地方（只看 12 字以上的句子：短句本来就该差不多长）。"""
    out: list[str] = []
    lens = [len(CJK.findall(s)) for s in sents]
    i = 0
    while i + 2 < len(sents):
        a = lens[i:i + 3]
        if min(a) >= 12 and max(a) - min(a) < 5:
            out.append(sents[i][:14] + "…")
            i += 3
        else:
            i += 1
    return out


def numbers(text: str) -> set[str]:
    return set(_NUM.findall(text or ""))


def report(markdown: str, *, lo: int, hi: int, baseline: str = "",
           brief: str = "") -> dict[str, Any]:
    """体检一篇稿子。返回 {ok, issues:[给模型看的修改意见], metrics:{…}}。

    baseline：去味之前的初稿。传了就查「有没有冒出新数字」。
    brief：事实材料。初稿没有、材料里有的数字是允许补进来的。
    """
    body = body_of(markdown)
    sents = sentences(markdown)
    words = cjk_count(markdown)
    stats = structure_stats(markdown)

    inflate, vague, presume = _hits(body, INFLATE), _hits(body, VAGUE), _hits(body, PRESUME)
    connect, filler = _hits(body, CONNECT), _hits(body, FILLER)
    not_but = len(_NOT_BUT.findall(body))
    not_only = len(_NOT_ONLY.findall(body))
    short = sum(1 for s in sents if 2 <= len(CJK.findall(s)) <= 8)
    uniform = _uniform_runs(sents)

    issues: list[str] = []
    if inflate:
        issues.append(f"意义膨胀的帽子词要删掉，直接从事实起句：{_fmt(inflate)}")
    if vague:
        issues.append(f"模糊归因要么换成具体来源（谁、哪份文件、哪天），给不出就整句删：{_fmt(vague)}")
    if presume:
        issues.append(f"不要替读者规定他怎么想，改成「更关键的是…」「我看是…」：{_fmt(presume)}")
    if sum(connect.values()) > MAX_CONNECT:
        issues.append(f"机械连接词全篇最多 {MAX_CONNECT} 处，现在 {sum(connect.values())} 处，"
                      f"删掉或换成带态度的转折（「问题就在这儿」）：{_fmt(connect)}")
    if sum(filler.values()) > MAX_FILLER:
        issues.append(f"虚词太多（{sum(filler.values())} 处，上限 {MAX_FILLER}），"
                      f"砍掉或换成具体数字、具体动词：{_fmt(filler)}")
    if not_but > MAX_NOT_BUT:
        issues.append(f"「不是…而是…」用了 {not_but} 次，上限 {MAX_NOT_BUT} 次，多出来的改成直接陈述")
    if not_only:
        issues.append(f"「不仅…更/而且…」出现 {not_only} 次，全部改掉，一句只说一件事")
    if short < MIN_SHORT:
        issues.append(f"8 个字以内的短句只有 {short} 处，至少要 {MIN_SHORT} 处（放在转折或下判断的地方）")
    if not BOLD_RANGE[0] <= stats["bold"] <= BOLD_RANGE[1]:
        issues.append(f"加粗现在 {stats['bold']} 处，要 5-8 处，只标关键判断句")
    if words < lo:
        issues.append(f"正文只有 {words} 汉字，下限 {lo}。只能从事实材料里补具体的数字、动作、时间点，"
                      "不许加形容词和感想凑字数")
    elif words > int(hi * 1.1):
        issues.append(f"正文 {words} 汉字，上限 {hi}。删重复的铺陈和可有可无的过渡句，事实一条不删")

    new_nums: list[str] = []
    if baseline:
        allowed = numbers(baseline) | numbers(brief)
        new_nums = sorted(numbers(markdown) - allowed, key=lambda x: (len(x), x))
        if new_nums:
            issues.append("出现了初稿和事实材料里都没有的数字，删掉或改回原来的："
                          + "、".join(new_nums[:8]))

    # 「连续三句一样长」只当提示，不单独触发返工：一句一停的口语号天生会中，
    # 实测为它返工一轮也改不掉，白花一次模型调用。有别的硬伤要返工时顺带提一句。
    if uniform and issues:
        issues.append("顺手把这几处连续三句差不多长的地方打散（切短一句或并长一句）："
                      + " / ".join(uniform[:3]))

    return {
        "ok": not issues,
        "issues": issues,
        "metrics": {
            "words": words, "bold": stats["bold"], "short": short,
            "connect": sum(connect.values()), "filler": sum(filler.values()),
            "not_but": not_but, "not_only": not_only,
            "inflate": sum(inflate.values()), "vague": sum(vague.values()),
            "presume": sum(presume.values()), "uniform": len(uniform),
            "new_numbers": len(new_nums),
        },
    }


def summary(rep: dict[str, Any]) -> str:
    """一行日志：把关键指标摆出来，出了稿能回头看当时是什么水平。"""
    m = rep["metrics"]
    return (f"{m['words']} 字｜连接词 {m['connect']}｜短句 {m['short']}｜"
            f"不是…而是 {m['not_but']}｜虚词 {m['filler']}｜加粗 {m['bold']}"
            + (f"｜帽子词 {m['inflate']}" if m["inflate"] else "")
            + (f"｜模糊归因 {m['vague']}" if m["vague"] else "")
            + (f"｜新数字 {m['new_numbers']}" if m["new_numbers"] else ""))
