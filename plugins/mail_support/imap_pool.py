"""
IMAP 断连常驻连接池 + 单店指数退避熔断器。

核心工程亮点：
1. 常驻连接池（ImapConnectionPool）：
   - 按 `store_id` 复用长连接，每次轮询前执行 `NOOP` 保活探测；
   - 遇到断连（`IMAP4.abort` / `OSError` / `TimeoutError` / `NOOP` 非 OK）自动销毁死连接并执行单次重连；
   - 支持注入 `connection_factory`（默认 `imaplib.IMAP4_SSL`），离线测试无需真实外网邮箱即可验证保活、重连与熔断全链路。
2. 单店指数退避熔断（Per-Store Exponential Backoff Circuit Breaker）：
   - 连续失败 1 次：记录告警并给出 60s 软退避（不立刻开闸，允许常驻池瞬时重连自愈）；
   - 连续失败 2 次：**单店熔断开启**，冷却 `1800s`（30 分钟）；
   - 连续失败 3 次：**指数退避升级**，冷却 `3600s`（60 分钟）；
   - 连续失败 >= 4 次：冷却 `7200s`（120 分钟封顶）；
   - 严格单店物理隔离：故障店跳过轮询，其他健康站点完全不受影响。
"""

from __future__ import annotations

import imaplib
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable

from plugins.mail_support.db import (
    DEFAULT_MAIL_DB_PATH,
    ensure_mail_db,
    parse_utc_str,
    utc_now,
    utc_now_str,
)

CIRCUIT_FAILURE_THRESHOLD = 2
BACKOFF_SCHEDULE_SECONDS = (60, 1800, 3600, 7200)


def compute_exponential_backoff(consecutive_failures: int) -> tuple[bool, int]:
    """根据连续失败次数计算是否开启熔断与退避秒数（60s 告警 -> 30m -> 60m -> 120m）。"""
    if consecutive_failures <= 0:
        return False, 0
    idx = min(consecutive_failures - 1, len(BACKOFF_SCHEDULE_SECONDS) - 1)
    backoff_sec = BACKOFF_SCHEDULE_SECONDS[idx]
    circuit_open = consecutive_failures >= CIRCUIT_FAILURE_THRESHOLD
    return circuit_open, backoff_sec


def is_store_in_cooldown(store_row: dict[str, Any] | sqlite3.Row, now_utc: datetime | None = None) -> bool:
    cd = store_row["cooldown_until"]
    if not cd:
        return False
    cur = now_utc or utc_now()
    return parse_utc_str(cd) > cur


def record_store_imap_failure(
    store_id: str,
    error_msg: str = "IMAP connection reset by peer",
    db_path: str = DEFAULT_MAIL_DB_PATH,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """记录单店 IMAP/Graph 断连失败，按指数退避策略触发或升级单店熔断冷却。"""
    ensure_mail_db(db_path)
    cur_dt = now_utc or utc_now()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM store_mailboxes WHERE store_id = ?", (store_id,)).fetchone()
        if not row:
            raise ValueError(f"未知店铺: {store_id}")

        fails = int(row["consecutive_failures"]) + 1
        circuit_open, backoff_sec = compute_exponential_backoff(fails)
        cooldown_until = utc_now_str(cur_dt + timedelta(seconds=backoff_sec)) if circuit_open else None

        conn.execute(
            """
            UPDATE store_mailboxes
            SET consecutive_failures = ?, backoff_seconds = ?, cooldown_until = ?, last_error = ?
            WHERE store_id = ?
            """,
            (fails, backoff_sec, cooldown_until, error_msg[:300], store_id),
        )
        conn.commit()
        return {
            "store_id": store_id,
            "consecutive_failures": fails,
            "circuit_open": circuit_open,
            "backoff_seconds": backoff_sec,
            "cooldown_until": cooldown_until,
            "last_error": error_msg[:300],
        }
    finally:
        conn.close()


def reset_store_circuit(store_id: str, db_path: str = DEFAULT_MAIL_DB_PATH) -> dict[str, Any]:
    """手动或自愈后恢复指定店铺熔断状态。"""
    ensure_mail_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT store_id FROM store_mailboxes WHERE store_id = ?", (store_id,)).fetchone()
        if not row:
            raise ValueError(f"未知店铺: {store_id}")
        conn.execute(
            """
            UPDATE store_mailboxes
            SET consecutive_failures = 0, backoff_seconds = 0, cooldown_until = NULL, last_error = ''
            WHERE store_id = ?
            """,
            (store_id,),
        )
        conn.commit()
        return {"store_id": store_id, "circuit_open": False, "consecutive_failures": 0}
    finally:
        conn.close()


class ImapConnectionPool:
    """按 store_id 维护的 IMAP 常驻长连接池，内置 NOOP 保活与断连自动重连。"""

    def __init__(
        self,
        connection_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self._factory = connection_factory or (lambda host, port: imaplib.IMAP4_SSL(host, port))
        self._pool: dict[str, Any] = {}
        self.stats: dict[str, int] = {"reused": 0, "reconnected": 0, "created": 0, "failed": 0}

    def acquire(
        self,
        store_id: str,
        host: str,
        port: int,
        email_address: str,
        auth_secret: str,
        db_path: str = DEFAULT_MAIL_DB_PATH,
    ) -> dict[str, Any]:
        """获取健康常驻连接：优先 NOOP 探活复用，断连自动销毁并重连，失败则写入单店指数退避熔断。"""
        existing = self._pool.get(store_id)
        if existing is not None:
            try:
                status, _ = existing.noop()
                if str(status).upper() == "OK":
                    self.stats["reused"] += 1
                    return {"ok": True, "store_id": store_id, "action": "reused_keepalive", "conn": existing}
            except Exception:
                pass
            self._close_quietly(store_id)

        try:
            conn = self._factory(host, port)
            conn.login(email_address, auth_secret)
            self._pool[store_id] = conn
            if existing is not None:
                self.stats["reconnected"] += 1
                action = "reconnected_after_drop"
            else:
                self.stats["created"] += 1
                action = "created_new"
            reset_store_circuit(store_id, db_path=db_path)
            return {"ok": True, "store_id": store_id, "action": action, "conn": conn}
        except Exception as exc:
            self.stats["failed"] += 1
            cb = record_store_imap_failure(store_id, error_msg=str(exc), db_path=db_path)
            return {"ok": False, "store_id": store_id, "action": "connect_failed", "circuit": cb}

    def _close_quietly(self, store_id: str) -> None:
        conn = self._pool.pop(store_id, None)
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    def close_all(self) -> None:
        for sid in list(self._pool.keys()):
            self._close_quietly(sid)
