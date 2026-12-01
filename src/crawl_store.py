"""SQLite persistence for ViralLab crawled social items (history, dedup, bookmarks).

Stores items from Tier 3 (OpenCLI / ego-lite), Playwright crawlers, and third-party
APIs into `output/virallab.db` so repeated searches never overwrite past finds—
saving crawl quota and reducing account-risk exposure on Xiaohongshu / Douyin / X.
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_DB_PATH = _PROJECT_ROOT / "output" / "virallab.db"


def get_db_path() -> Path:
    override = (os.environ.get("VIRALLAB_DB_PATH") or "").strip()
    if override:
        return Path(override)
    return _DEFAULT_DB_PATH


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS crawled_items (
            url TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            views TEXT NOT NULL DEFAULT 'N/A',
            views_int INTEGER NOT NULL DEFAULT 0,
            content_type TEXT NOT NULL DEFAULT 'video',
            source_engine TEXT NOT NULL DEFAULT 'crawler',
            keywords_json TEXT NOT NULL DEFAULT '[]',
            starred INTEGER NOT NULL DEFAULT 0,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_crawled_platform_seen ON crawled_items(platform, last_seen_at DESC)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_crawled_starred ON crawled_items(starred, last_seen_at DESC)"
    )
    return conn


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    try:
        keywords = json.loads(row["keywords_json"] or "[]")
        if not isinstance(keywords, list):
            keywords = []
    except Exception:
        keywords = []
    return {
        "url": row["url"],
        "platform": row["platform"],
        "title": row["title"],
        "description": row["description"],
        "views": row["views"],
        "views_int": int(row["views_int"] or 0),
        "content_type": row["content_type"],
        "source_engine": row["source_engine"],
        "keywords": keywords,
        "starred": bool(row["starred"]),
        "first_seen_at": row["first_seen_at"],
        "last_seen_at": row["last_seen_at"],
    }


def save_crawled_items(
    items: list[dict[str, Any]],
    *,
    keywords: list[str] | None = None,
    source_engine: str = "crawler",
    db_path: Path | None = None,
) -> int:
    """Upsert crawled items by URL, merging keyword tags and preserving starred flags."""
    if not items:
        return 0
    now = _utc_now_iso()
    add_kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    saved = 0
    with _connect(db_path) as conn:
        for item in items:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url:
                continue
            platform = (item.get("platform") or "unknown").strip().lower()
            title = (item.get("title") or url).strip()[:300]
            desc = (item.get("description") or "").strip()[:800]
            views_int = int(item.get("views_int") or 0)
            views = str(item.get("views") or (views_int if views_int else "N/A"))
            content_type = (item.get("content_type") or "video").strip().lower()
            engine = (item.get("source_engine") or source_engine or "crawler").strip().lower()

            existing = conn.execute(
                "SELECT keywords_json, views_int, description FROM crawled_items WHERE url = ?",
                (url,),
            ).fetchone()
            if existing:
                try:
                    prev_kws = json.loads(existing["keywords_json"] or "[]")
                    if not isinstance(prev_kws, list):
                        prev_kws = []
                except Exception:
                    prev_kws = []
                merged_kws = list(dict.fromkeys(prev_kws + add_kws))[:20]
                best_views_int = max(int(existing["views_int"] or 0), views_int)
                best_views = views if views_int >= int(existing["views_int"] or 0) else str(best_views_int or "N/A")
                best_desc = desc if len(desc) >= len(existing["description"] or "") else (existing["description"] or "")
                conn.execute(
                    """
                    UPDATE crawled_items
                    SET title = ?, description = ?, views = ?, views_int = ?,
                        content_type = ?, source_engine = ?, keywords_json = ?, last_seen_at = ?
                    WHERE url = ?
                    """,
                    (
                        title,
                        best_desc,
                        best_views,
                        best_views_int,
                        content_type,
                        engine,
                        json.dumps(merged_kws, ensure_ascii=False),
                        now,
                        url,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO crawled_items (
                        url, platform, title, description, views, views_int,
                        content_type, source_engine, keywords_json, starred,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        url,
                        platform,
                        title,
                        desc,
                        views,
                        views_int,
                        content_type,
                        engine,
                        json.dumps(add_kws[:20], ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            saved += 1
        conn.commit()
    return saved


def query_crawled_items(
    *,
    platform: str = "",
    query: str = "",
    starred_only: bool = False,
    limit: int = 50,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Query saved crawl history with optional platform, text/keyword filter, and bookmark filter."""
    lim = max(1, min(int(limit or 50), 200))
    clauses: list[str] = []
    params: list[Any] = []

    p = (platform or "").strip().lower()
    if p and p != "all":
        if p == "xhs":
            p = "xiaohongshu"
        clauses.append("platform = ?")
        params.append(p)

    if starred_only:
        clauses.append("starred = 1")

    q = (query or "").strip()
    if q:
        like = f"%{q}%"
        clauses.append("(title LIKE ? OR description LIKE ? OR keywords_json LIKE ?)")
        params.extend([like, like, like])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT * FROM crawled_items
        {where_sql}
        ORDER BY starred DESC, last_seen_at DESC
        LIMIT ?
    """
    params.append(lim)
    with _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [_row_to_dict(r) for r in rows]


def toggle_star(url: str, *, starred: bool | None = None, db_path: Path | None = None) -> dict[str, Any]:
    """Star or unstar a saved item by URL."""
    u = (url or "").strip()
    if not u:
        return {"ok": False, "error": "URL is required."}
    with _connect(db_path) as conn:
        row = conn.execute("SELECT starred FROM crawled_items WHERE url = ?", (u,)).fetchone()
        if not row:
            return {"ok": False, "error": "Item not found in saved history."}
        new_val = (1 if starred else 0) if starred is not None else (0 if row["starred"] else 1)
        conn.execute("UPDATE crawled_items SET starred = ? WHERE url = ?", (new_val, u))
        conn.commit()
    return {"ok": True, "url": u, "starred": bool(new_val)}


def get_store_stats(db_path: Path | None = None) -> dict[str, Any]:
    """Return total saved count, starred count, and per-platform breakdown."""
    with _connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM crawled_items").fetchone()[0]
        starred = conn.execute("SELECT COUNT(*) FROM crawled_items WHERE starred = 1").fetchone()[0]
        rows = conn.execute(
            "SELECT platform, COUNT(*) AS cnt FROM crawled_items GROUP BY platform ORDER BY cnt DESC"
        ).fetchall()
    return {
        "total": int(total or 0),
        "starred": int(starred or 0),
        "by_platform": {r["platform"]: int(r["cnt"]) for r in rows},
    }
