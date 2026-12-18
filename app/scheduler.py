"""定时任务：每天固定时刻自动出稿（默认只建草稿，不发布）。

不用 APScheduler，一个 asyncio 循环就够：每 30 秒扫一次 schedules 表，
到点且今天没跑过就执行。进程重启也不会重复跑（看 last_run 日期）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from . import pipeline, topic_score, topics

log = logging.getLogger("scheduler")

_running: set[int] = set()
# 同一天同一档位只允许一条任务在跑。键里必须带 account_id：
# 两个账号可以配同一个时段（都 08:00 morning），那是各出一篇，不是重复。
_running_slots: set[tuple[str, str, int]] = set()

# 生成卡住多久算失败（分钟）。生图/模型偶尔会挂死：连接不断但不返回，
# 线程就卡在那儿，文章永远停在 generating，用户看到的就是「生成不了」。
STALE_GEN_MINUTES = 12


def reap_stale_articles(minutes: int | None = None) -> list[int]:
    """把「生成中」但长时间没有进展的稿子标成失败。

    启动时 lifespan 里那次清理只管重启前留下的；进程不重启就没人管，
    所以这里放进定时器，每 30 秒扫一次。
    """
    from . import db

    try:
        raw = (minutes if minutes is not None
               else (db.get_setting("stale_gen_minutes") or STALE_GEN_MINUTES))
        limit = int(raw)
    except Exception:  # noqa: BLE001 - 读不到设置（表还没建/值坏了）就用默认
        limit = STALE_GEN_MINUTES
    if limit <= 0:          # 设 0 表示关掉这个看门狗
        return []

    now = datetime.now()
    done: list[int] = []
    try:
        rows = db.query("SELECT id, updated_at FROM articles WHERE status='generating'")
    except Exception:  # noqa: BLE001
        return []

    for r in rows:
        try:
            seen = datetime.strptime(str(r["updated_at"])[:19], "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            continue
        if (now - seen).total_seconds() < limit * 60:
            continue
        db.update("articles", r["id"], {
            "status": "failed", "stage": "failed",
            "error": (f"生成超过 {limit} 分钟没有进展，已自动中止（生图或模型调用卡住了）。"
                      "先看一眼模型/生图服务是否正常，再点「重新写一篇」。"),
        })
        log.warning("清理卡死的生成任务 article=%s（%d 分钟无进展）", r["id"], limit)
        done.append(int(r["id"]))
    return done


def due_schedules(now: datetime | None = None) -> list[dict[str, Any]]:
    now = now or datetime.now()
    rows = db_schedules()
    out = []
    for s in rows:
        if not s.get("enabled"):
            continue
        if s["id"] in _running:
            continue
        if now.hour < s["hour"] or (now.hour == s["hour"] and now.minute < s["minute"]):
            continue
        if (s.get("last_run") or "")[:10] == now.strftime("%Y-%m-%d"):
            continue
        out.append(s)
    return out


def db_schedules() -> list[dict[str, Any]]:
    from . import db

    return [dict(r) for r in db.query("SELECT * FROM schedules ORDER BY id")]


def run_schedule(schedule: dict[str, Any]) -> dict[str, Any]:
    """执行一条定时任务。返回执行摘要。"""
    from . import db

    sid = schedule["id"]
    if sid in _running:
        return {"skipped": True}
    acc_id = int(schedule.get("account_id") or 0)
    # 同一档位（同一天 + 同账号 + 同 slot）只允许一条在跑。
    # 否则「自动触发」和「手动点运行」会同时进去：两边都还没写 topics 记录，
    # slot_has_article 都返回 False，于是同一档位出两篇稿（12-01 就这样重复过）。
    # 注意带 account_id：两个号配同一时段是正常需求，不能互相挡。
    slot_key = (db.today(), str(schedule.get("slot") or ""), acc_id)
    if slot_key in _running_slots:
        log.info("档位 %s 正在生成，跳过任务「%s」", slot_key, schedule.get("name"))
        return {"skipped": True, "reason": "同一档位正在生成中"}
    _running.add(sid)
    _running_slots.add(slot_key)
    started = db.now()
    job_id = db.insert("jobs", {
        "kind": "schedule", "article_id": None, "status": "running",
        "log": f"定时任务「{schedule['name']}」开始", "started_at": started,
    })
    try:
        day = db.today()
        # 按账号判重：同一天同一档，A 号出了稿不该影响 B 号
        if topics.slot_has_article(day, schedule["slot"], acc_id):
            msg = f"{day} 的 {schedule['slot']} 档（账号 {acc_id}）已有记录，跳过"
            db.update("jobs", job_id, {"status": "success", "log": msg, "finished_at": db.now()})
            db.update("schedules", sid, {"last_run": db.now()})
            return {"skipped": True, "reason": msg}

        # 1. 选题：五维争议打分（weibo-hot-topic-scoring 技能）
        #    不再让模型「凭感觉挑一条」，而是先出决策卡再决定写不写
        cands = topics.candidates(25)
        if not cands:
            raise RuntimeError("热搜抓取失败，三级降级都没有拿到候选")
        scored = topic_score.pick(
            cands, slot=schedule["slot"],
            source_line=f"{'+'.join(topics.enabled_sources())} 榜单 {len(cands)} 条",
            domain=(pipeline.get_account(acc_id).get("topic_domain") or ""))
        picked = scored["item"]
        card = scored["card"]
        db.update("jobs", job_id, {"log": card})
        if picked is None:
            # 只有「全部候选都被硬排除」才会走到这儿——分低不算，分低就降级硬写
            raise RuntimeError(
                "全部候选都命中了硬排除（涉政/案件/通稿/广告等），今天确实没有可写的题；"
                "完整决策卡见本任务日志")
        selection = scored.get("decision_reason") or ""
        axis = scored.get("axis") or ""

        # 选中的题查不到报道就没法写实（只能空谈或者编），先换榜上下一条够分的再试。
        # 最多看 3 条；都查不到就还写第一条——宁可出一篇只谈词条本身的稿，也不空档。
        acc = pipeline.get_account(acc_id)
        found: dict[str, Any] | None = None
        if (pipeline.check_kwargs(acc).get("profile", "article") == "article"
                and int(db.get_setting("research_enabled", 1) or 0)
                and (acc.get("content_mode") or "article") != "photo"):
            from . import research

            pool = [picked] + [x for x in scored.get("ranked") or []
                               if x is not picked and int(x.get("total") or 0) >= 50][:2]
            tried: list[str] = []
            for cand in pool:
                res = research.research(cand["word"])
                if res.get("ok"):
                    found = res
                    if cand is not picked:
                        card += (f"\n\n换题：{'、'.join(tried)} 查不到可用报道，"
                                 f"改写《{cand['word']}》（{cand.get('total')} 分）")
                        db.update("jobs", job_id, {"log": card})
                        picked = cand
                        axis = cand.get("axis") or ""
                        selection = (cand.get("why") or {}).get("C") or ""
                    break
                tried.append(f"《{cand['word']}》（{res.get('why')}）")

        topic_id = topics.remember(
            day, schedule["slot"], picked["word"], source="weibo",
            rank=picked.get("rank"), heat=picked.get("num"),
            note=card,
            score=int(picked.get("total") or 0),
            axis=axis,
            decision_reason=selection,
            account_id=acc_id,
        )
        db.update("jobs", job_id,
                  {"log": f"选题：{picked['word']}（{picked.get('total')} 分 [{picked.get('grade') or scored['grade']}]"
                          f"{'，弱热点日降级' if scored.get('weak_day') else ''}，"
                          f"轴心 {axis or '待定'}）"})

        # 2. 建文章 + 生成
        article_id = pipeline.create_article(
            account_id=acc_id, title=picked["word"],
            slot=schedule["slot"], created_by="scheduler", topic_id=topic_id,
        )
        db.execute("UPDATE topics SET article_id=? WHERE id=?", (article_id, topic_id))
        db.update("jobs", job_id, {"article_id": article_id})
        if found:
            pipeline.save_research(article_id, found)   # 写稿时直接用，不再搜第二遍

        pipeline.run_generation(
            article_id,
            # 定时任务也走去 AI 味（默认开，设置页可关）。多花 20-40 秒，
            # 但不走的话自动出的稿子会明显比手动点「去 AI 味」的那批更像机器写的。
            humanize=bool(db.get_setting("humanize_schedule", 1)),
        )
        db.update("jobs", job_id, {"log": f"生成完成 article={article_id}"})

        # 3. 建草稿
        if schedule.get("push_draft"):
            pipeline.push_draft(article_id)
            db.update("jobs", job_id, {"log": f"草稿已创建 article={article_id}"})

        db.update("jobs", job_id, {"status": "success", "finished_at": db.now()})
        db.update("schedules", sid, {"last_run": db.now()})
        return {"ok": True, "article_id": article_id, "topic": picked["word"]}
    except Exception as exc:  # noqa: BLE001
        log.exception("定时任务失败")
        # 别把前面写进去的决策卡盖掉——那正是排查「今天为什么没出稿」的唯一线索
        prev = db.query_one("SELECT log FROM jobs WHERE id=?", (job_id,))
        prev_log = (prev["log"] if prev else "") or ""
        msg = f"失败：{type(exc).__name__}: {exc}"
        db.update("jobs", job_id, {"status": "failed",
                                   "log": (prev_log + "\n\n" + msg).strip() if prev_log else msg,
                                   "finished_at": db.now()})
        # 稿子已经建出来了就把状态也写失败：否则它会永远停在「生成中」，
        # 界面上看不出出错，用户只会觉得「怎么一直是空的」
        try:
            job_row = db.query_one("SELECT article_id FROM jobs WHERE id=?", (job_id,))
            art_id = job_row["article_id"] if job_row else None
            if art_id:
                db.update("articles", art_id, {
                    "status": "failed", "stage": "failed",
                    "error": f"定时任务失败：{type(exc).__name__}: {str(exc)[:200]}",
                })
                log.info("已把失败的文章标为 failed: article=%s", art_id)
        except Exception:  # noqa: BLE001 - 兜底失败也不能影响任务收尾
            log.exception("写文章失败状态失败")
        db.update("schedules", sid, {"last_run": db.now()})
        return {"ok": False, "error": str(exc)}
    finally:
        _running.discard(sid)
        _running_slots.discard(slot_key)


async def loop(interval_seconds: int = 30) -> None:
    log.info("定时器启动，每 %s 秒检查一次", interval_seconds)
    while True:
        try:
            stale = reap_stale_articles()
            if stale:
                log.info("已清理卡住的生成任务：%s", stale)
            # 人物图文也会卡在 generating（生图挂死），一并收尾
            from . import charposts

            stale_posts = charposts.reap_stale_posts()
            if stale_posts:
                log.info("已清理卡住的人物图文：%s", stale_posts)
            from . import studio

            stale_jobs = studio.reap_stale()
            if stale_jobs:
                log.info("已清理卡住的生图任务：%s", stale_jobs)
        except Exception:  # noqa: BLE001
            log.exception("清理卡住的生成任务失败")
        try:
            for s in due_schedules():
                log.info("触发定时任务 %s", s["name"])
                await asyncio.to_thread(run_schedule, s)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("定时器循环异常")
        await asyncio.sleep(interval_seconds)


def next_run_text(s: dict[str, Any]) -> str:
    last = (s.get("last_run") or "")[:10]
    today = datetime.now().strftime("%Y-%m-%d")
    when = "今天" if last != today else "明天"
    return f"{when} {int(s['hour']):02d}:{int(s['minute']):02d}"
