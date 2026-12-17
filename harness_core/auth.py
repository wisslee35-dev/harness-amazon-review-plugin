"""
企业级 RBAC 鉴权与权限治理模块。

安全基线：
1. PBKDF2-SHA256（120,000 轮）+ 16 字节随机盐，严禁明文存储；
2. 32 字节安全随机 Token（24h 有效期），支持 Bearer Header 与 HttpOnly Cookie；
3. admin / operator 角色隔离，越权管理接口严格拦截返回 HTTP 403；
4. 所有对外用户投影严格禁止查询 password_salt / password_hash。
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, HTTPException, Request

from harness_core.db_core import DEFAULT_HARNESS_DB, get_harness_conn, init_harness_db, utc_now_iso

DEFAULT_ACCOUNTS = [
    ("admin", "系统管理员", "admin", "admin123"),
    ("ops", "跨境运营专员", "operator", "ops123"),
]


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120000)
    return dk.hex()


def ensure_default_users(db_path: str = DEFAULT_HARNESS_DB) -> None:
    init_harness_db(db_path)
    conn = get_harness_conn(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if cnt == 0:
            now = utc_now_iso()
            for username, display_name, role, raw_pwd in DEFAULT_ACCOUNTS:
                salt = secrets.token_hex(16)
                pwd_hash = _hash_password(raw_pwd, salt)
                conn.execute(
                    """
                    INSERT OR IGNORE INTO users
                        (username, display_name, role, password_salt, password_hash, is_active, created_at)
                    VALUES (?, ?, ?, ?, ?, 1, ?)
                    """,
                    (username, display_name, role, salt, pwd_hash, now),
                )
            conn.commit()
    finally:
        conn.close()


def authenticate_user(username: str, password: str, db_path: str = DEFAULT_HARNESS_DB) -> dict[str, Any] | None:
    ensure_default_users(db_path)
    uname = (username or "").strip().lower()
    if not uname or not password:
        return None
    conn = get_harness_conn(db_path)
    try:
        row = conn.execute(
            "SELECT username, display_name, role, password_salt, password_hash, is_active "
            "FROM users WHERE LOWER(username) = ?",
            (uname,),
        ).fetchone()
        if not row or row["is_active"] != 1:
            return None
        expected = _hash_password(password, row["password_salt"])
        if not hmac.compare_digest(expected, row["password_hash"]):
            return None

        token = secrets.token_urlsafe(32)
        now = datetime.now(timezone.utc)
        expires = (now + timedelta(hours=24)).isoformat()
        conn.execute(
            "INSERT INTO user_sessions (token, username, role, expires_at, created_at) VALUES (?, ?, ?, ?, ?)",
            (token, row["username"], row["role"], expires, now.isoformat()),
        )
        conn.commit()
        return {
            "token": token,
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "expires_at": expires,
        }
    finally:
        conn.close()


def verify_session_token(token: str | None, db_path: str = DEFAULT_HARNESS_DB) -> dict[str, Any] | None:
    if not token:
        return None
    ensure_default_users(db_path)
    conn = get_harness_conn(db_path)
    try:
        row = conn.execute(
            """
            SELECT s.token, s.username, s.role, s.expires_at, u.display_name, u.is_active
            FROM user_sessions s
            JOIN users u ON s.username = u.username
            WHERE s.token = ?
            """,
            (token.strip(),),
        ).fetchone()
        if not row or row["is_active"] != 1:
            return None
        exp = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        if exp <= datetime.now(timezone.utc):
            conn.execute("DELETE FROM user_sessions WHERE token = ?", (token.strip(),))
            conn.commit()
            return None
        return {
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "expires_at": row["expires_at"],
        }
    finally:
        conn.close()


def revoke_session_token(token: str | None, db_path: str = DEFAULT_HARNESS_DB) -> None:
    if not token:
        return
    init_harness_db(db_path)
    conn = get_harness_conn(db_path)
    try:
        conn.execute("DELETE FROM user_sessions WHERE token = ?", (token.strip(),))
        conn.commit()
    finally:
        conn.close()


def list_users_safe(db_path: str = DEFAULT_HARNESS_DB) -> list[dict[str, Any]]:
    """安全用户列表投影：物理禁止 SELECT password_salt 和 password_hash。"""
    ensure_default_users(db_path)
    conn = get_harness_conn(db_path)
    try:
        rows = conn.execute(
            "SELECT id, username, display_name, role, is_active, created_at FROM users ORDER BY id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def create_user(
    username: str,
    display_name: str,
    password: str,
    role: str = "operator",
    db_path: str = DEFAULT_HARNESS_DB,
) -> dict[str, Any]:
    ensure_default_users(db_path)
    uname = username.strip().lower()
    if len(uname) < 2 or len(password) < 6:
        raise ValueError("用户名至少 2 位，密码至少 6 位")
    if role not in ("admin", "operator"):
        raise ValueError("角色仅限 admin 或 operator")

    salt = secrets.token_hex(16)
    pwd_hash = _hash_password(password, salt)
    now = utc_now_iso()
    conn = get_harness_conn(db_path)
    try:
        exists = conn.execute("SELECT 1 FROM users WHERE LOWER(username) = ?", (uname,)).fetchone()
        if exists:
            raise ValueError(f"用户名 {uname} 已存在")
        conn.execute(
            """
            INSERT INTO users (username, display_name, role, password_salt, password_hash, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (uname, display_name.strip() or uname, role, salt, pwd_hash, now),
        )
        conn.commit()
        return {"username": uname, "display_name": display_name.strip() or uname, "role": role, "is_active": 1}
    finally:
        conn.close()


def extract_token_from_request(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return request.cookies.get("harness_session")


def make_auth_dependencies(db_path_getter):
    """生成绑定指定 db_path 的 FastAPI RBAC 依赖项。"""

    def get_current_user(request: Request) -> dict[str, Any]:
        token = extract_token_from_request(request)
        user = verify_session_token(token, db_path=db_path_getter())
        if not user:
            raise HTTPException(status_code=401, detail="未登录或会话已过期")
        return user

    def require_admin(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="权限不足：仅管理员(admin)可执行此操作")
        return user

    return get_current_user, require_admin
