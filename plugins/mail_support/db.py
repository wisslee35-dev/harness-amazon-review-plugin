"""
项目三（mail-support）数据库初始化与安全数据模型。

核心表结构（7 张表）：
1. store_mailboxes：欧美多站点邮箱配置（auth_secret 仅驻服务端，严禁通过任何 API/Tool 投影暴露）
2. erp_orders：ERP 订单与物流轨迹表
3. kb_articles：按 store_id + category 硬隔离的售后知识库
4. inbound_emails：买家来信队列（覆盖系统注入块、HEIC 图、重复图哈希、视频附件、PDF 发票、模糊图等难点场景）
5. media_cache：多模态附件 SHA-256 内容哈希去重缓存表
6. email_drafts：五段式 RAG 工单草稿与置信度分级路由表
7. review_audit_log：零凭证隔离审发台操作审计日志

注意：所有时间戳严格使用 UTC 时区感知时间（datetime.now(timezone.utc)），满足 AST 时区护栏要求。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_MAIL_DB_PATH = os.path.join(PROJECT_ROOT, "data", "mail_support.db")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_now_str(dt: datetime | None = None) -> str:
    cur = dt or utc_now()
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    return cur.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_str(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _create_schema(cur: sqlite3.Cursor) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS store_mailboxes (
            store_id TEXT PRIMARY KEY,
            store_name TEXT NOT NULL,
            site TEXT NOT NULL,
            default_category TEXT NOT NULL,
            protocol TEXT NOT NULL,            -- 'IMAP' | 'MS_GRAPH'
            imap_host TEXT NOT NULL DEFAULT '',
            imap_port INTEGER NOT NULL DEFAULT 993,
            email_address TEXT NOT NULL,
            auth_secret TEXT NOT NULL,         -- 仅驻服务端，严禁透出到任何返回体
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            backoff_seconds INTEGER NOT NULL DEFAULT 0,
            cooldown_until TEXT,               -- UTC ISO 8601 熔断截止时间
            last_error TEXT NOT NULL DEFAULT '',
            is_enabled INTEGER NOT NULL DEFAULT 1
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS erp_orders (
            order_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            sku TEXT NOT NULL,
            category TEXT NOT NULL,
            buyer_email TEXT NOT NULL,
            logistics_status TEXT NOT NULL,
            tracking_no TEXT NOT NULL,
            eta_date TEXT NOT NULL,
            warranty_months INTEGER NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS kb_articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            store_id TEXT NOT NULL,
            category TEXT NOT NULL,
            lang TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS inbound_emails (
            email_id TEXT PRIMARY KEY,
            store_id TEXT NOT NULL,
            category TEXT NOT NULL,
            sender_email TEXT NOT NULL,
            subject TEXT NOT NULL,
            raw_body TEXT NOT NULL,
            attachment_name TEXT,
            attachment_type TEXT,              -- 'image' | 'blurry_image' | 'video' | 'pdf_order' | null
            attachment_content TEXT,           -- 附件文本载荷或 base64 特征，用于 SHA-256 哈希去重
            received_at TEXT NOT NULL,
            processed INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS media_cache (
            content_hash TEXT PRIMARY KEY,
            attachment_type TEXT NOT NULL,
            original_format TEXT NOT NULL DEFAULT '',
            normalized_format TEXT NOT NULL DEFAULT '',
            parsed_summary TEXT NOT NULL,
            extracted_order_id TEXT,
            parse_ok INTEGER NOT NULL,
            quality_score REAL,
            created_at TEXT NOT NULL
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS email_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email_id TEXT UNIQUE NOT NULL,
            store_id TEXT NOT NULL,
            detected_lang TEXT NOT NULL,
            stripped_system_chars INTEGER NOT NULL DEFAULT 0,
            matched_order_id TEXT,
            kb_title TEXT,
            kb_backend TEXT NOT NULL DEFAULT 'sqlite_hybrid_vector',
            attachment_hash TEXT,
            attachment_note TEXT,
            confidence REAL NOT NULL,
            route_status TEXT NOT NULL,        -- 'AUTO_READY' | 'NEEDS_HUMAN'
            escalation_reason TEXT NOT NULL DEFAULT '',
            draft_subject TEXT NOT NULL,
            draft_body TEXT NOT NULL,
            draft_mode TEXT NOT NULL DEFAULT 'deterministic_template',
            review_status TEXT NOT NULL DEFAULT 'PENDING', -- 'PENDING' | 'SENT' | 'DISCARDED'
            reviewed_by TEXT NOT NULL DEFAULT '',
            reviewer_note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            reviewed_at TEXT
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS review_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draft_id INTEGER NOT NULL,
            action TEXT NOT NULL,
            operator TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )


def init_mail_database(db_path: str = DEFAULT_MAIL_DB_PATH, reset: bool = True) -> dict[str, Any]:
    """初始化（或重置）多语种跨境 AI 邮件客服演示数据库。"""
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    if reset and os.path.exists(db_path):
        os.remove(db_path)

    conn = sqlite3.connect(db_path)
    try:
        cur = conn.cursor()
        _create_schema(cur)

        if not reset:
            existing = cur.execute("SELECT COUNT(1) FROM store_mailboxes").fetchone()[0]
            if existing > 0:
                conn.commit()
                return {"db_path": db_path, "initialized": False, "stores": existing}

        now_dt = utc_now()
        now_s = utc_now_str(now_dt)

        stores = [
            (
                "US_MATTRESS",
                "美国床垫旗舰店",
                "US",
                "mattress",
                "MS_GRAPH",
                "outlook.office365.com",
                993,
                "support-us@demo-brand.com",
                "SECRET_OAUTH2_TOKEN_US_9981",
                0,
                0,
                None,
                "",
                1,
            ),
            (
                "DE_SLEEP",
                "德国睡眠官网店",
                "DE",
                "mattress",
                "IMAP",
                "imap.de-mail-demo.local",
                993,
                "hilfe-de@demo-brand.com",
                "SECRET_IMAP_PASS_DE_7742",
                0,
                0,
                None,
                "",
                1,
            ),
            (
                "UK_HOME",
                "英国移动空调专营店",
                "UK",
                "appliance",
                "IMAP",
                "imap.uk-mail-demo.local",
                993,
                "care-uk@demo-brand.com",
                "SECRET_IMAP_PASS_UK_5510",
                0,
                0,
                None,
                "",
                1,
            ),
        ]
        cur.executemany(
            """
            INSERT INTO store_mailboxes (
                store_id, store_name, site, default_category, protocol,
                imap_host, imap_port, email_address, auth_secret,
                consecutive_failures, backoff_seconds, cooldown_until, last_error, is_enabled
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            stores,
        )

        orders = [
            (
                "ORD-DE-8801",
                "DE_SLEEP",
                "NW-MAT-28-Q",
                "mattress",
                "hans.mueller@web.de",
                "IN_TRANSIT（DHL 干线派送中）",
                "DHL-DE-994021",
                "2026-12-18",
                120,
            ),
            (
                "ORD-US-4412",
                "US_MATTRESS",
                "NW-MAT-28-Q",
                "mattress",
                "sarah.j@gmail.com",
                "DELIVERED（已签收3天）",
                "UPS-1Z998231",
                "2026-12-10",
                120,
            ),
            (
                "ORD-UK-3309",
                "UK_HOME",
                "NW-AC-12K",
                "appliance",
                "oliver.k@yahoo.co.uk",
                "DELIVERED（已签收14天）",
                "DPD-UK-77812",
                "2026-11-29",
                24,
            ),
        ]
        cur.executemany("INSERT INTO erp_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", orders)

        kb = [
            (
                "DE_SLEEP",
                "mattress",
                "de",
                "德国站床垫物流追踪与120晚试睡政策",
                "德国站床垫提供 120 晚免费试睡与 10 年质保（120 Monate）。若包裹处于 IN_TRANSIT 状态，通常 2~3 个工作日内送达，可提供 DHL 跟踪号查询。",
                now_s,
            ),
            (
                "US_MATTRESS",
                "mattress",
                "en",
                "美国站床垫拆箱回弹与拉链售后指引",
                "28cm 混合床垫真空压缩拆箱后需等待 48~72 小时完全回弹。若出现外罩拉链开裂或边角脱线且图片清晰确认，直接为买家补发全新外罩或提供部分退款方案。",
                now_s,
            ),
            (
                "UK_HOME",
                "appliance",
                "en",
                "英国站移动空调2年质保与故障排查",
                "12000BTU 移动空调享有 24 个月官方质保（非 120 晚试睡）。若反馈制冷异常或 E1/E4 报错，请核查排风管密封与滤网灰尘，必要时安排 DPD 换新。",
                now_s,
            ),
        ]
        cur.executemany(
            "INSERT INTO kb_articles (store_id, category, lang, title, content, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            kb,
        )

        emails = [
            # EM-001：德国买家来信，顶部和底部混入英文 Shopify/Amazon 系统注入模板块
            (
                "EM-001",
                "DE_SLEEP",
                "mattress",
                "hans.mueller@web.de",
                "Wo ist meine Matratze? Bestellung ORD-DE-8801",
                (
                    "--- System Metadata (Do Not Translate) ---\n"
                    "Platform: Shopify DE | Order Status Notification | Support Ticket #9981\n"
                    "------------------------------------------\n"
                    "Hallo Support-Team, ich habe vor fünf Tagen die 28cm Matratze bestellt, "
                    "aber das Paket ist noch nicht angekommen. Können Sie mir bitte sagen, "
                    "wann meine Bestellung geliefert wird? Vielen Dank!\n"
                    "--- End of Customer Message ---\n"
                    "Please reply within 24 hours according to SLA policy."
                ),
                None,
                None,
                None,
                utc_now_str(now_dt - timedelta(minutes=25)),
                0,
            ),
            # EM-002：美国买家发来 HEIC 清晰故障图（验证 HEIC->JPEG 适配 + 高置信放行）
            (
                "EM-002",
                "US_MATTRESS",
                "mattress",
                "sarah.j@gmail.com",
                "Zipper issue on my new mattress",
                "Hi, I received my mattress 3 days ago, and the outer cover zipper is broken. Attached is a photo of the zipper and my order invoice.",
                "zipper_broken_clear.heic",
                "image",
                "CLEAR_PHOTO_BYTES::ZIPPER_TEAR_AT_CORNER::ORD-US-4412",
                utc_now_str(now_dt - timedelta(minutes=18)),
                0,
            ),
            # EM-003：相同照片字节换文件名重发（验证 SHA-256 内容哈希去重缓存命中）
            (
                "EM-003",
                "US_MATTRESS",
                "mattress",
                "sarah.j@gmail.com",
                "Re: Zipper issue (sending photo again)",
                "Sorry, resending the same photo just in case you didn't receive the attachment for ORD-US-4412.",
                "IMG_9921_copy.jpg",
                "image",
                "CLEAR_PHOTO_BYTES::ZIPPER_TEAR_AT_CORNER::ORD-US-4412",
                utc_now_str(now_dt - timedelta(minutes=12)),
                0,
            ),
            # EM-004：英国买家发来视频附件（验证静态视觉模型无法核实 -> 置信度强制压低转人工）
            (
                "EM-004",
                "UK_HOME",
                "appliance",
                "oliver.k@yahoo.co.uk",
                "Portable AC making loud noise - ORD-UK-3309",
                "Hello, my 12000BTU portable AC is making a strange rattling noise. Please see the attached video clip.",
                "ac_noise_clip.mp4",
                "video",
                "VIDEO_BINARY_STREAM::MP4_UNSUPPORTED_FOR_STATIC_VISION",
                utc_now_str(now_dt - timedelta(minutes=8)),
                0,
            ),
            # EM-005：英国买家发来 PDF 发票附件（正文未写订单号 -> PDF 抽取 ORD-UK-3309 并命中 UK 24 个月质保）
            (
                "EM-005",
                "UK_HOME",
                "appliance",
                "oliver.k@yahoo.co.uk",
                "Question about warranty period",
                "Hi team, could you confirm how long the warranty is for my portable air conditioner? Order details are in the attached PDF.",
                "invoice_uk_ac.pdf",
                "pdf_order",
                "PDF_TEXT::Invoice #ORD-UK-3309::SKU:NW-AC-12K::Amount:329GBP",
                utc_now_str(now_dt - timedelta(minutes=3)),
                0,
            ),
        ]
        cur.executemany(
            "INSERT INTO inbound_emails VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            emails,
        )

        conn.commit()
        return {
            "db_path": db_path,
            "initialized": True,
            "stores": len(stores),
            "orders": len(orders),
            "kb_articles": len(kb),
            "inbound_emails": len(emails),
        }
    finally:
        conn.close()


def ensure_mail_db(db_path: str = DEFAULT_MAIL_DB_PATH) -> str:
    if not os.path.isfile(db_path):
        init_mail_database(db_path=db_path, reset=True)
    else:
        conn = sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='store_mailboxes'"
            ).fetchone()
            if not row:
                conn.close()
                init_mail_database(db_path=db_path, reset=True)
                return db_path
        finally:
            try:
                conn.close()
            except Exception:
                pass
    return db_path
