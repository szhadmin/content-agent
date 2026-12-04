"""发布数据与内容复盘：人工录入不可自动获取的公众号表现指标。"""
from __future__ import annotations

from datetime import date
from typing import Any

from . import db

# 数量按微信后台所示整数录入；完读率为百分数（0–100），空值表示未采集。
METRICS = {
    "read_count": ("阅读量", 2_147_483_647),
    "share_count": ("转发量", 2_147_483_647),
    "like_count": ("点赞量", 2_147_483_647),
    "comment_count": ("留言量", 2_147_483_647),
    "favorite_count": ("在看量", 2_147_483_647),
    "favorite_save_count": ("收藏量", 2_147_483_647),
    "read_complete_rate": ("完读率(%)", 100),
}


def _clean(payload: dict[str, Any]) -> dict[str, Any]:
    allowed = set(METRICS) | {"snapshot_date", "notes"}
    extra = set(payload) - allowed
    if extra:
        raise ValueError("未知字段：" + ", ".join(sorted(extra)))
    day = str(payload.get("snapshot_date") or date.today().isoformat()).strip()
    try:
        date.fromisoformat(day)
    except ValueError as exc:
        raise ValueError("snapshot_date 须为 YYYY-MM-DD") from exc
    result: dict[str, Any] = {"snapshot_date": day}
    for key, (_, maximum) in METRICS.items():
        value = payload.get(key)
        if value in (None, ""):
            result[key] = None
            continue
        if isinstance(value, bool):
            raise ValueError(f"{METRICS[key][0]}须为非负数")
        try:
            number = float(value) if key == "read_complete_rate" else int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{METRICS[key][0]}格式错误") from exc
        if number < 0 or number > maximum or (key != "read_complete_rate" and number != int(number)):
            raise ValueError(f"{METRICS[key][0]}超出有效范围")
        result[key] = number
    notes = payload.get("notes", "")
    if not isinstance(notes, str) or len(notes) > 2000:
        raise ValueError("备注须为 2000 字以内文本")
    result["notes"] = notes.strip()
    return result


def save(article_id: int, payload: dict[str, Any], username: str = "") -> dict[str, Any]:
    article = db.query_one("SELECT id, title, status, platform FROM articles WHERE id=?", (article_id,))
    if not article:
        raise LookupError("稿件不存在")
    if (article["platform"] or "wechat") != "wechat":
        raise ValueError("发布复盘目前仅支持公众号稿件")
    if article["status"] != "published":
        raise ValueError("只可为已发布稿件录入表现数据")
    values = _clean(payload)
    now = db.now()
    data = {**values, "article_id": article_id, "updated_at": now, "updated_by": username}
    db.execute(
        "INSERT INTO article_analytics (article_id,snapshot_date,read_count,share_count,like_count,comment_count,favorite_count,favorite_save_count,read_complete_rate,notes,updated_at,updated_by) "
        "VALUES (:article_id,:snapshot_date,:read_count,:share_count,:like_count,:comment_count,:favorite_count,:favorite_save_count,:read_complete_rate,:notes,:updated_at,:updated_by) "
        "ON CONFLICT(article_id,snapshot_date) DO UPDATE SET read_count=excluded.read_count,share_count=excluded.share_count,like_count=excluded.like_count,comment_count=excluded.comment_count,favorite_count=excluded.favorite_count,favorite_save_count=excluded.favorite_save_count,read_complete_rate=excluded.read_complete_rate,notes=excluded.notes,updated_at=excluded.updated_at,updated_by=excluded.updated_by",
        (article_id, values["snapshot_date"], values["read_count"], values["share_count"], values["like_count"], values["comment_count"], values["favorite_count"], values["favorite_save_count"], values["read_complete_rate"], values["notes"], now, username),
    )
    return get(article_id, values["snapshot_date"])


def get(article_id: int, snapshot_date: str | None = None) -> dict[str, Any] | None:
    if snapshot_date:
        try:
            date.fromisoformat(snapshot_date)
        except ValueError as exc:
            raise ValueError("snapshot_date 须为 YYYY-MM-DD") from exc
    row = db.query_one(
        "SELECT * FROM article_analytics WHERE article_id=? AND snapshot_date=COALESCE(?, (SELECT MAX(snapshot_date) FROM article_analytics WHERE article_id=?))",
        (article_id, snapshot_date, article_id),
    )
    return db.row_to_dict(row)


def list_rows(page: int = 1, page_size: int = 20, account_id: int | None = None,
              start: str | None = None, end: str | None = None) -> dict[str, Any]:
    page, page_size = max(1, page), min(100, max(1, page_size))
    where = ["a.status='published'", "COALESCE(a.platform,'wechat')='wechat'"]
    args: list[Any] = []
    if account_id:
        where.append("a.account_id=?"); args.append(account_id)
    if start:
        date.fromisoformat(start); where.append("COALESCE(m.snapshot_date,substr(a.published_at,1,10))>=?"); args.append(start)
    if end:
        date.fromisoformat(end); where.append("COALESCE(m.snapshot_date,substr(a.published_at,1,10))<=?"); args.append(end)
    clause = " AND ".join(where)
    total = db.query_one(f"SELECT COUNT(*) n FROM articles a LEFT JOIN article_analytics m ON m.id=(SELECT id FROM article_analytics WHERE article_id=a.id ORDER BY snapshot_date DESC LIMIT 1) WHERE {clause}", args)["n"]
    rows = db.query(
        f"SELECT a.id article_id,a.account_id,a.title,a.published_at,a.publish_id,m.* FROM articles a LEFT JOIN article_analytics m ON m.id=(SELECT id FROM article_analytics WHERE article_id=a.id ORDER BY snapshot_date DESC LIMIT 1) WHERE {clause} ORDER BY a.published_at DESC,a.id DESC LIMIT ? OFFSET ?",
        [*args, page_size, (page-1)*page_size],
    )
    summary = db.query_one(
        f"SELECT COUNT(*) articles, SUM(COALESCE(m.read_count,0)) reads,SUM(COALESCE(m.share_count,0)) shares,SUM(COALESCE(m.like_count,0)) likes,SUM(COALESCE(m.comment_count,0)) comments FROM articles a LEFT JOIN article_analytics m ON m.id=(SELECT id FROM article_analytics WHERE article_id=a.id ORDER BY snapshot_date DESC LIMIT 1) WHERE {clause}", args,
    )
    return {"items": [db.row_to_dict(r) for r in rows], "total": total, "page": page,
            "page_size": page_size, "pages": (total+page_size-1)//page_size,
            "summary": dict(summary) if summary else {}}
