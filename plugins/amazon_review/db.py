"""
SQLite 双层缓存与多 ASIN 持久化底座。

表结构：
1. products: 竞品基础信息与站内真实星级分布（5~1 星真实百分比，用于分层加权纠偏）
2. raw_reviews: 缓存层 1（采集到的评论原文，含变体 variant、VP 认证、来源切片，按 asin+review_id 全局去重）
3. ai_extractions: 缓存层 2（AI 结构化抽取结果，重跑报表 0 费用，增量抓取仅对未抽取的评论扣费）

遵循工程铁律：
- 同一流程多表写入复用同一连接并单事务提交，杜绝 database is locked。
- 全程使用 datetime.now(timezone.utc)，杜绝裸 datetime.now()。
"""

import hashlib
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DB_PATH = os.path.join(BASE_DIR, "data", "amazon_reviews.db")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_conn(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: str = DEFAULT_DB_PATH) -> None:
    conn = get_conn(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS products (
                asin TEXT PRIMARY KEY,
                site TEXT NOT NULL DEFAULT 'US',
                title TEXT NOT NULL DEFAULT '',
                total_ratings INTEGER NOT NULL DEFAULT 0,
                star_distribution_json TEXT NOT NULL DEFAULT '{}',
                category_schema TEXT NOT NULL DEFAULT 'general',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS raw_reviews (
                review_id TEXT PRIMARY KEY,
                asin TEXT NOT NULL,
                site TEXT NOT NULL DEFAULT 'US',
                stars INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL,
                review_date TEXT NOT NULL DEFAULT '',
                helpful_votes INTEGER NOT NULL DEFAULT 0,
                variant TEXT NOT NULL DEFAULT 'Default',
                verified_purchase INTEGER NOT NULL DEFAULT 1,
                author TEXT NOT NULL DEFAULT '',
                source_slice TEXT NOT NULL DEFAULT 'manual',
                ingested_at TEXT NOT NULL,
                FOREIGN KEY (asin) REFERENCES products(asin) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_raw_reviews_asin ON raw_reviews(asin);
            CREATE INDEX IF NOT EXISTS idx_raw_reviews_asin_stars ON raw_reviews(asin, stars);

            CREATE TABLE IF NOT EXISTS ai_extractions (
                review_id TEXT PRIMARY KEY,
                asin TEXT NOT NULL,
                schema_name TEXT NOT NULL DEFAULT 'general',
                buyer_role TEXT NOT NULL,
                user_role TEXT NOT NULL,
                evidence_type TEXT NOT NULL,
                usage_scene TEXT NOT NULL,
                key_focus TEXT NOT NULL,
                sentiment TEXT NOT NULL,
                extractor_mode TEXT NOT NULL,
                extracted_at TEXT NOT NULL,
                FOREIGN KEY (review_id) REFERENCES raw_reviews(review_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_ai_extractions_asin ON ai_extractions(asin);

            CREATE TABLE IF NOT EXISTS review_translations (
                review_id TEXT PRIMARY KEY,
                asin TEXT NOT NULL,
                detected_lang TEXT NOT NULL DEFAULT 'en',
                title_zh TEXT NOT NULL DEFAULT '',
                body_zh TEXT NOT NULL DEFAULT '',
                translator_mode TEXT NOT NULL DEFAULT 'local_glossary_fallback',
                translated_at TEXT NOT NULL,
                FOREIGN KEY (review_id) REFERENCES raw_reviews(review_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_review_translations_asin ON review_translations(asin);

            CREATE TABLE IF NOT EXISTS crawler_profiles (
                profile_id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                request_count INTEGER NOT NULL DEFAULT 0,
                rate_limit_hits INTEGER NOT NULL DEFAULT 0,
                cooldown_until TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rotation_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_profile TEXT NOT NULL,
                to_profile TEXT NOT NULL,
                reason TEXT NOT NULL,
                cooldown_sec INTEGER NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'operator',
                password_salt TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS harness_config (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                model TEXT NOT NULL DEFAULT 'deepseek-chat',
                reasoning_effort TEXT NOT NULL DEFAULT 'medium',
                speed_mode TEXT NOT NULL DEFAULT 'balanced',
                updated_by TEXT NOT NULL DEFAULT 'system',
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS agent_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_trace_json TEXT NOT NULL DEFAULT '[]',
                model_used TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_agent_messages_user ON agent_messages(username, id);

            CREATE TABLE IF NOT EXISTS crawl_tasks (
                task_id TEXT PRIMARY KEY,
                asin TEXT NOT NULL,
                site TEXT NOT NULL DEFAULT 'DE',
                origin TEXT NOT NULL DEFAULT 'https://www.amazon.de',
                keywords_json TEXT NOT NULL DEFAULT '[]',
                max_pages_per_slice INTEGER NOT NULL DEFAULT 10,
                status TEXT NOT NULL DEFAULT 'pending',
                collected_count INTEGER NOT NULL DEFAULT 0,
                slice_index INTEGER NOT NULL DEFAULT 0,
                total_slices INTEGER NOT NULL DEFAULT 0,
                status_text TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_crawl_tasks_status ON crawl_tasks(status, created_at);
            """
        )
        conn.commit()
    finally:
        conn.close()


def normalize_star_distribution(raw_dist: dict[Any, Any] | None) -> dict[str, float]:
    """将各种格式的星级占比（如 {5: 68} 或 {'5': 0.68}）标准化为总和为 1.0 的比例字典。"""
    if not raw_dist:
        return {}
    parsed: dict[str, float] = {}
    for k, v in raw_dist.items():
        try:
            star_key = str(int(str(k).strip()))
            if star_key in ("1", "2", "3", "4", "5"):
                val = float(v)
                if val > 0:
                    parsed[star_key] = val
        except (ValueError, TypeError):
            continue
    total = sum(parsed.values())
    if total <= 0:
        return {}
    return {str(s): round(parsed.get(str(s), 0.0) / total, 6) for s in (5, 4, 3, 2, 1)}


def review_fingerprint(stars: int, author: str, title: str, body: str) -> str:
    """结合星级、作者、标题与剥离变体前缀后的正文计算指纹，既能合并新旧 DOM 重复抓取，又不误删不同买家的同款短评。"""
    cleaned = re.sub(r"^(?:colou?r\s*name|size|style|farbe|größe)\s*:\s*\S+\s+", "", (body or "").strip(), flags=re.I)
    norm_body = re.sub(r"\s+", "", cleaned).lower()[:200]
    norm_title = re.sub(r"\s+", "", (title or "")).lower()[:80]
    norm_author = re.sub(r"\s+", "", (author or "")).lower()[:40]
    key = f"{stars}|{norm_author}|{norm_title}|{norm_body}"
    return hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:16]


def deduplicate_product_reviews(asin: str, db_path: str = DEFAULT_DB_PATH) -> int:
    """清理同一 ASIN 下内容指纹完全一致的重复评论，优先保留带真实变体（非 Default）的记录。"""
    init_db(db_path)
    asin_clean = asin.strip().upper()
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT review_id, stars, author, title, body, variant, helpful_votes FROM raw_reviews WHERE asin = ?",
            (asin_clean,),
        ).fetchall()
        groups: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            fp = review_fingerprint(r["stars"], r["author"], r["title"], r["body"])
            groups.setdefault(fp, []).append(dict(r))

        to_delete: list[str] = []
        for items in groups.values():
            if len(items) <= 1:
                continue
            items.sort(
                key=lambda x: (
                    0 if x["variant"] != "Default" else 1,
                    0 if not x["review_id"].startswith("RH") else 1,
                    -int(x["helpful_votes"] or 0),
                )
            )
            for dup in items[1:]:
                to_delete.append(dup["review_id"])

        if to_delete:
            conn.executemany("DELETE FROM raw_reviews WHERE review_id = ?", [(rid,) for rid in to_delete])
            conn.commit()
        return len(to_delete)
    finally:
        conn.close()


def ingest_reviews_batch(
    asin: str,
    reviews: list[dict[str, Any]],
    site: str = "US",
    title: str = "",
    total_ratings: int = 0,
    star_distribution: dict[Any, Any] | None = None,
    category_schema: str = "general",
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """
    幂等写入一批竞品评论（单事务提交）：
    - 自动创建或更新 products 元信息与真实星级分布；
    - raw_reviews 按 review_id 使用 INSERT OR IGNORE 全局去重。
    """
    init_db(db_path)
    asin_clean = asin.strip().upper()
    if not asin_clean:
        raise ValueError("ASIN 不能为空")

    now = utc_now_iso()
    norm_dist = normalize_star_distribution(star_distribution)

    conn = get_conn(db_path)
    try:
        existing = conn.execute(
            "SELECT title, total_ratings, star_distribution_json, category_schema FROM products WHERE asin = ?",
            (asin_clean,),
        ).fetchone()

        final_title = title.strip() or (existing["title"] if existing else f"Amazon Product {asin_clean}")
        final_total_ratings = total_ratings if total_ratings > 0 else (existing["total_ratings"] if existing else 0)
        final_dist_json = (
            json.dumps(norm_dist, ensure_ascii=False)
            if norm_dist
            else (existing["star_distribution_json"] if existing else "{}")
        )
        final_schema = category_schema or (existing["category_schema"] if existing else "general")

        conn.execute(
            """
            INSERT INTO products (asin, site, title, total_ratings, star_distribution_json, category_schema, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(asin) DO UPDATE SET
                site = excluded.site,
                title = excluded.title,
                total_ratings = excluded.total_ratings,
                star_distribution_json = excluded.star_distribution_json,
                category_schema = excluded.category_schema,
                updated_at = excluded.updated_at
            """,
            (asin_clean, site.upper(), final_title, final_total_ratings, final_dist_json, final_schema, now),
        )

        inserted = 0
        skipped = 0
        for item in reviews:
            rid = str(item.get("review_id", "")).strip()
            body = str(item.get("body", "")).strip()
            if not rid or not body:
                skipped += 1
                continue
            try:
                stars = int(round(float(item.get("stars", 5))))
            except (ValueError, TypeError):
                stars = 5
            stars = max(1, min(5, stars))

            try:
                helpful = max(0, int(item.get("helpful_votes", 0)))
            except (ValueError, TypeError):
                helpful = 0

            vp_raw = item.get("verified_purchase", True)
            vp = 1 if str(vp_raw).strip().lower() in ("1", "true", "yes", "verified", "y") else 0

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO raw_reviews (
                    review_id, asin, site, stars, title, body, review_date,
                    helpful_votes, variant, verified_purchase, author, source_slice, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    asin_clean,
                    str(item.get("site", site)).upper(),
                    stars,
                    str(item.get("title", "")).strip(),
                    body,
                    str(item.get("review_date", "")).strip(),
                    helpful,
                    str(item.get("variant", "Default")).strip() or "Default",
                    vp,
                    str(item.get("author", "")).strip(),
                    str(item.get("source_slice", "extension")).strip() or "extension",
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1

        conn.commit()

        # 执行内容指纹二次去重（保留带真实变体的记录），避免不同抓取入口 ID 不一致产生重复评论
        dedup_removed = 0
        existing_rows = conn.execute(
            "SELECT review_id, stars, author, title, body, variant, helpful_votes FROM raw_reviews WHERE asin = ?",
            (asin_clean,),
        ).fetchall()
        fp_groups: dict[str, list[dict[str, Any]]] = {}
        for er in existing_rows:
            fp_groups.setdefault(review_fingerprint(er["stars"], er["author"], er["title"], er["body"]), []).append(dict(er))
        dup_ids: list[str] = []
        for items in fp_groups.values():
            if len(items) > 1:
                items.sort(
                    key=lambda x: (
                        0 if x["variant"] != "Default" else 1,
                        0 if not x["review_id"].startswith("RH") else 1,
                        -int(x["helpful_votes"] or 0),
                    )
                )
                dup_ids.extend(x["review_id"] for x in items[1:])
        if dup_ids:
            conn.executemany("DELETE FROM raw_reviews WHERE review_id = ?", [(rid,) for rid in dup_ids])
            conn.commit()
            dedup_removed = len(dup_ids)

        total_cached = conn.execute(
            "SELECT COUNT(*) FROM raw_reviews WHERE asin = ?", (asin_clean,)
        ).fetchone()[0]
        return {
            "asin": asin_clean,
            "site": site.upper(),
            "received": len(reviews),
            "new_inserted": max(0, inserted - dedup_removed),
            "duplicates_skipped": skipped + dedup_removed,
            "total_in_cache": total_cached,
            "has_true_star_distribution": bool(json.loads(final_dist_json)),
        }
    finally:
        conn.close()


def list_products(db_path: str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT p.asin, p.site, p.title, p.total_ratings, p.star_distribution_json,
                   p.category_schema, p.updated_at,
                   (SELECT COUNT(*) FROM raw_reviews r WHERE r.asin = p.asin) AS raw_count,
                   (SELECT COUNT(*) FROM ai_extractions e WHERE e.asin = p.asin) AS extracted_count
            FROM products p
            ORDER BY p.updated_at DESC
            """
        ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["star_distribution"] = json.loads(item.pop("star_distribution_json") or "{}")
            result.append(item)
        return result
    finally:
        conn.close()


def delete_product(asin: str, db_path: str = DEFAULT_DB_PATH) -> bool:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        cur = conn.execute("DELETE FROM products WHERE asin = ?", (asin.strip().upper(),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def query_reviews(
    asin: str,
    stars: int | None = None,
    only_negative: bool = False,
    variant: str = "",
    verified_purchase: int | None = None,
    key_focus: str = "",
    sentiment: str = "",
    keyword: str = "",
    sort_by: str = "helpful",
    page: int = 1,
    page_size: int = 20,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """支持多维条件筛选与分页的评论浏览查询接口，同时返回可选筛选项 facets。"""
    init_db(db_path)
    asin_clean = asin.strip().upper()
    conn = get_conn(db_path)
    try:
        where = ["r.asin = ?"]
        params: list[Any] = [asin_clean]

        if stars is not None and 1 <= stars <= 5:
            where.append("r.stars = ?")
            params.append(stars)
        elif only_negative:
            where.append("r.stars <= 2")

        if variant.strip():
            where.append("r.variant = ?")
            params.append(variant.strip())

        if verified_purchase in (0, 1):
            where.append("r.verified_purchase = ?")
            params.append(verified_purchase)

        if key_focus.strip():
            where.append("e.key_focus = ?")
            params.append(key_focus.strip())

        if sentiment.strip():
            where.append("e.sentiment = ?")
            params.append(sentiment.strip())

        if keyword.strip():
            kw = f"%{keyword.strip().lower()}%"
            where.append("(LOWER(r.title) LIKE ? OR LOWER(r.body) LIKE ? OR LOWER(r.author) LIKE ?)")
            params.extend([kw, kw, kw])

        where_sql = " AND ".join(where)
        order_map = {
            "helpful": "r.helpful_votes DESC, r.stars ASC, r.review_id DESC",
            "stars_asc": "r.stars ASC, r.helpful_votes DESC, r.review_id DESC",
            "stars_desc": "r.stars DESC, r.helpful_votes DESC, r.review_id DESC",
            "recent": "r.review_date DESC, r.review_id DESC",
        }
        order_sql = order_map.get(sort_by, order_map["helpful"])

        total = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM raw_reviews r
            LEFT JOIN ai_extractions e ON r.review_id = e.review_id
            WHERE {where_sql}
            """,
            params,
        ).fetchone()[0]

        safe_page = max(1, page)
        safe_size = max(1, min(100, page_size))
        offset = (safe_page - 1) * safe_size

        rows = conn.execute(
            f"""
            SELECT r.review_id, r.asin, r.site, r.stars, r.title, r.body, r.review_date,
                   r.helpful_votes, r.variant, r.verified_purchase, r.author, r.source_slice,
                   e.buyer_role, e.user_role, e.evidence_type, e.usage_scene, e.key_focus, e.sentiment, e.extractor_mode,
                   t.detected_lang, t.title_zh, t.body_zh, t.translator_mode
            FROM raw_reviews r
            LEFT JOIN ai_extractions e ON r.review_id = e.review_id
            LEFT JOIN review_translations t ON r.review_id = t.review_id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, safe_size, offset],
        ).fetchall()

        # 返回当前 ASIN 的可用筛选项（变体、痛点标签）
        variants = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT variant FROM raw_reviews WHERE asin = ? ORDER BY variant",
                (asin_clean,),
            ).fetchall()
            if r[0]
        ]
        focuses = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT key_focus FROM ai_extractions WHERE asin = ? ORDER BY key_focus",
                (asin_clean,),
            ).fetchall()
            if r[0]
        ]

        return {
            "asin": asin_clean,
            "total": total,
            "page": safe_page,
            "page_size": safe_size,
            "total_pages": max(1, (total + safe_size - 1) // safe_size),
            "items": [dict(r) for r in rows],
            "facets": {"variants": variants, "key_focuses": focuses},
        }
    finally:
        conn.close()


# ==================== Chrome MV3 深度采集任务队列（Harness/MCP <-> Chrome 联动） ====================

def _format_crawl_task(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["keywords"] = json.loads(d.pop("keywords_json", "[]") or "[]")
    except json.JSONDecodeError:
        d["keywords"] = []
    return d


def create_crawl_task(
    asin: str,
    site: str = "DE",
    origin: str = "https://www.amazon.de",
    keywords: list[str] | None = None,
    max_pages_per_slice: int = 10,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """创建一条待 Chrome MV3 扩展认领的深度采集任务（自动清理超过 5 分钟无心跳的僵尸 running 任务）。"""
    init_db(db_path)
    asin_clean = asin.strip().upper()
    site_clean = (site or "DE").strip().upper()
    origin_clean = (origin or "https://www.amazon.de").strip().rstrip("/")
    kw_list = [k.strip() for k in (keywords or []) if str(k).strip()]
    safe_pages = max(1, min(10, int(max_pages_per_slice or 10)))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()

    conn = get_conn(db_path)
    try:
        # 自动清理超过 5 分钟未上报任何心跳的僵尸 running 任务，防止卡死队列
        running_rows = conn.execute("SELECT task_id, updated_at FROM crawl_tasks WHERE status = 'running'").fetchall()
        for rr in running_rows:
            try:
                upd_dt = datetime.fromisoformat(rr["updated_at"])
                if upd_dt.tzinfo is None:
                    upd_dt = upd_dt.replace(tzinfo=timezone.utc)
                if (now_dt - upd_dt).total_seconds() > 300:
                    conn.execute(
                        "UPDATE crawl_tasks SET status = 'failed', status_text = ?, last_error = ?, updated_at = ?, completed_at = ? WHERE task_id = ?",
                        (
                            "超过 5 分钟无进度心跳（扩展可能已关闭），已自动释放任务队列",
                            "stale_worker_timeout",
                            now,
                            now,
                            rr["task_id"],
                        ),
                    )
            except ValueError:
                continue
        conn.commit()

        existing = conn.execute(
            "SELECT * FROM crawl_tasks WHERE asin = ? AND status IN ('pending', 'running') ORDER BY created_at DESC LIMIT 1",
            (asin_clean,),
        ).fetchone()
        if existing:
            res = _format_crawl_task(existing)
            res["reused_existing"] = True
            return res

        task_id = f"CT_{asin_clean}_{hashlib.sha1(f'{asin_clean}|{now}'.encode('utf-8')).hexdigest()[:8].upper()}"
        conn.execute(
            """
            INSERT INTO crawl_tasks (
                task_id, asin, site, origin, keywords_json, max_pages_per_slice,
                status, collected_count, slice_index, total_slices,
                status_text, last_error, created_at, updated_at, completed_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, 0, 0, ?, '', ?, ?, '')
            """,
            (
                task_id,
                asin_clean,
                site_clean,
                origin_clean,
                json.dumps(kw_list, ensure_ascii=False),
                safe_pages,
                f"任务已入队，等待本机 Chrome MV3 扩展自动认领采集 {asin_clean}（{site_clean}）...",
                now,
                now,
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM crawl_tasks WHERE task_id = ?", (task_id,)).fetchone()
        res = _format_crawl_task(row)
        res["reused_existing"] = False
        return res
    finally:
        conn.close()


def claim_next_crawl_task(db_path: str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    """供 Chrome MV3 扩展轮询认领下一条 pending 深度采集任务（原子置为 running）。"""
    init_db(db_path)
    now = utc_now_iso()
    conn = get_conn(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM crawl_tasks WHERE status = 'pending' ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE crawl_tasks SET status = 'running', status_text = ?, updated_at = ? WHERE task_id = ?",
            ("Chrome 扩展已认领，正在后台执行多维切片深度采集...", now, row["task_id"]),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM crawl_tasks WHERE task_id = ?", (row["task_id"],)).fetchone()
        return _format_crawl_task(updated) if updated else None
    finally:
        conn.close()


def update_crawl_task_progress(
    task_id: str,
    collected_count: int = 0,
    slice_index: int = 0,
    total_slices: int = 0,
    status_text: str = "",
    last_error: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """更新运行中任务的实时切片与评论去重进度。"""
    init_db(db_path)
    now = utc_now_iso()
    conn = get_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE crawl_tasks
            SET collected_count = ?, slice_index = ?, total_slices = ?,
                status_text = ?, last_error = ?, updated_at = ?
            WHERE task_id = ?
            """,
            (
                max(0, int(collected_count)),
                max(0, int(slice_index)),
                max(0, int(total_slices)),
                status_text or "",
                last_error or "",
                now,
                task_id.strip(),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM crawl_tasks WHERE task_id = ?", (task_id.strip(),)).fetchone()
        return _format_crawl_task(row) if row else None
    finally:
        conn.close()


def complete_crawl_task(
    task_id: str,
    status: str = "completed",
    collected_count: int = 0,
    slice_index: int = 0,
    total_slices: int = 0,
    status_text: str = "",
    last_error: str = "",
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any] | None:
    """标记采集任务结束（completed / blocked / failed）。"""
    init_db(db_path)
    safe_status = status if status in ("completed", "blocked", "failed", "cancelled") else "completed"
    now = utc_now_iso()
    conn = get_conn(db_path)
    try:
        conn.execute(
            """
            UPDATE crawl_tasks
            SET status = ?, collected_count = ?, slice_index = ?, total_slices = ?,
                status_text = ?, last_error = ?, updated_at = ?, completed_at = ?
            WHERE task_id = ?
            """,
            (
                safe_status,
                max(0, int(collected_count)),
                max(0, int(slice_index)),
                max(0, int(total_slices)),
                status_text or "",
                last_error or "",
                now,
                now,
                task_id.strip(),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM crawl_tasks WHERE task_id = ?", (task_id.strip(),)).fetchone()
        return _format_crawl_task(row) if row else None
    finally:
        conn.close()


def get_crawl_task(task_id: str, db_path: str = DEFAULT_DB_PATH) -> dict[str, Any] | None:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        row = conn.execute("SELECT * FROM crawl_tasks WHERE task_id = ?", (task_id.strip(),)).fetchone()
        return _format_crawl_task(row) if row else None
    finally:
        conn.close()


def list_crawl_tasks(limit: int = 10, db_path: str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM crawl_tasks ORDER BY created_at DESC LIMIT ?",
            (max(1, min(50, int(limit))),),
        ).fetchall()
        return [_format_crawl_task(r) for r in rows]
    finally:
        conn.close()
