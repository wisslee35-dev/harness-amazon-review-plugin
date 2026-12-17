"""
Harness 底座持久化存储（与具体业务数据物理隔离）。

管理底座级元数据表：
- users: RBAC 用户账号（PBKDF2-SHA256 加盐哈希）
- user_sessions: 24h 会话 Token
- harness_config: 模型 / 推理档位 / 速度档位持久化配置
- agent_messages: 按用户物理隔离的 Agent 对话历史与真实 Tool Call 轨迹
"""

import os
import sqlite3
from datetime import datetime, timezone

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_HARNESS_DB = os.path.join(PROJECT_ROOT, "data", "harness_platform.db")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_harness_conn(db_path: str = DEFAULT_HARNESS_DB) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_harness_db(db_path: str = DEFAULT_HARNESS_DB) -> None:
    conn = get_harness_conn(db_path)
    try:
        conn.executescript(
            """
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
                runtime_engine TEXT NOT NULL DEFAULT 'deep_agents',
                model TEXT NOT NULL DEFAULT 'deepseek-chat',
                reasoning_effort TEXT NOT NULL DEFAULT 'medium',
                speed_mode TEXT NOT NULL DEFAULT 'balanced',
                enabled_skills_json TEXT NOT NULL DEFAULT '[]',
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
            """
        )
        # 向后兼容老库自动平滑迁移新列（runtime_engine / enabled_skills_json）
        cols = {row[1] for row in conn.execute("PRAGMA table_info(harness_config)").fetchall()}
        if "runtime_engine" not in cols:
            conn.execute("ALTER TABLE harness_config ADD COLUMN runtime_engine TEXT NOT NULL DEFAULT 'deep_agents'")
        if "enabled_skills_json" not in cols:
            conn.execute("ALTER TABLE harness_config ADD COLUMN enabled_skills_json TEXT NOT NULL DEFAULT '[]'")
        conn.commit()
    finally:
        conn.close()
