"""
多账号 Profile 限流轮换与指数退避冷却调度器（对标原项目五防风控架构）。

核心机制：
1. 维护多个独立采集槽位 / 浏览器 Profile（如 profile_01 / profile_02 / profile_03）；
2. 每次抓取前调用 acquire_profile()，按「健康优先 + 负载均衡（请求最少优先）」分配账号；
3. 当任一 Profile 遭遇 HTTP 429 / 503 / 验证码 / 登录墙时，调用 report_rate_limit()：
   - 该账号立刻进入指数退避冷却期（180s → 360s → 600s）；
   - 自动切换并推荐下一个健康的备用 Profile 接力断点续采；
   - 若全部账号都处于冷却期，则触发全局安全熔断（all_in_cooldown=True）并给出最短等待秒数，绝不硬冲封号；
4. 所有轮换记录持久化落库，可在工作台实时查看，并支持面试现场一键演练「429 限流自动轮换」全流程。
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from plugins.amazon_review.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso

DEFAULT_PROFILES = [
    ("profile_01", "Chrome 账号槽位 #1 (主号)"),
    ("profile_02", "Chrome 账号槽位 #2 (备用号 A)"),
    ("profile_03", "Chrome 账号槽位 #3 (备用号 B)"),
]


def _ensure_default_profiles(conn) -> None:
    cnt = conn.execute("SELECT COUNT(*) FROM crawler_profiles").fetchone()[0]
    if cnt == 0:
        now = utc_now_iso()
        for pid, label in DEFAULT_PROFILES:
            conn.execute(
                """
                INSERT OR IGNORE INTO crawler_profiles (
                    profile_id, label, status, request_count, rate_limit_hits,
                    cooldown_until, last_error, updated_at
                ) VALUES (?, ?, 'active', 0, 0, '', '', ?)
                """,
                (pid, label, now),
            )
        conn.commit()


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def get_scheduler_status(db_path: str = DEFAULT_DB_PATH) -> dict[str, Any]:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        _ensure_default_profiles(conn)
        now = datetime.now(timezone.utc)
        rows = conn.execute("SELECT * FROM crawler_profiles ORDER BY profile_id").fetchall()

        profiles = []
        active_count = 0
        for r in rows:
            item = dict(r)
            cd_dt = _parse_iso(item["cooldown_until"])
            remaining = 0
            if item["status"] == "cooldown" and cd_dt:
                if cd_dt <= now:
                    # 冷却期已结束，自动恢复为 active
                    conn.execute(
                        "UPDATE crawler_profiles SET status='active', cooldown_until='', updated_at=? WHERE profile_id=?",
                        (now.isoformat(), item["profile_id"]),
                    )
                    item["status"] = "active"
                    item["cooldown_until"] = ""
                else:
                    remaining = max(1, int((cd_dt - now).total_seconds()))
            if item["status"] == "active":
                active_count += 1
            item["cooldown_remaining_sec"] = remaining
            profiles.append(item)

        conn.commit()
        logs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, from_profile, to_profile, reason, cooldown_sec, created_at FROM rotation_events ORDER BY id DESC LIMIT 20"
            ).fetchall()
        ]
        return {
            "active_profiles": active_count,
            "total_profiles": len(profiles),
            "all_in_cooldown": active_count == 0,
            "profiles": profiles,
            "recent_rotations": logs,
        }
    finally:
        conn.close()


def acquire_profile(slice_name: str = "", db_path: str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """分配一个当前健康且请求量最均衡的 Profile；若全部在冷却则返回最短等待时间。"""
    status = get_scheduler_status(db_path)
    healthy = [p for p in status["profiles"] if p["status"] == "active"]
    if not healthy:
        min_wait = min((p["cooldown_remaining_sec"] for p in status["profiles"] if p["cooldown_remaining_sec"] > 0), default=60)
        return {
            "ok": False,
            "all_in_cooldown": True,
            "profile_id": None,
            "wait_seconds": min_wait,
            "message": f"全部 {status['total_profiles']} 个采集账号均处于限流冷却期，安全熔断等待 {min_wait}s 后重试。",
        }

    # 轮询均衡：优先选累计请求数最少的健康账号
    healthy.sort(key=lambda p: (p["request_count"], p["profile_id"]))
    chosen = healthy[0]

    conn = get_conn(db_path)
    try:
        conn.execute(
            "UPDATE crawler_profiles SET request_count = request_count + 1, updated_at = ? WHERE profile_id = ?",
            (utc_now_iso(), chosen["profile_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "ok": True,
        "all_in_cooldown": False,
        "profile_id": chosen["profile_id"],
        "label": chosen["label"],
        "slice_name": slice_name,
        "request_count": chosen["request_count"] + 1,
    }


def report_rate_limit(
    profile_id: str,
    reason: str = "HTTP 429 Too Many Requests",
    base_cooldown_sec: int = 180,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """
    上报某账号遭遇限流/验证码：
    - 按指数退避进入冷却（第1次 1x，第2次 2x，第3次及以上 3.3x）；
    - 自动选出下一个健康备用账号并写入轮换日志。
    """
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        _ensure_default_profiles(conn)
        row = conn.execute("SELECT * FROM crawler_profiles WHERE profile_id = ?", (profile_id,)).fetchone()
        if not row:
            # 自动注册未知 profile_id
            conn.execute(
                """
                INSERT INTO crawler_profiles (profile_id, label, status, request_count, rate_limit_hits, cooldown_until, last_error, updated_at)
                VALUES (?, ?, 'active', 1, 0, '', '', ?)
                """,
                (profile_id, f"自定义槽位 ({profile_id})", utc_now_iso()),
            )
            hits = 1
        else:
            hits = int(row["rate_limit_hits"]) + 1

        multiplier = 1 if hits == 1 else (2 if hits == 2 else 3.33)
        cooldown_sec = int(round(base_cooldown_sec * multiplier))
        now = datetime.now(timezone.utc)
        until_iso = (now + timedelta(seconds=cooldown_sec)).isoformat()

        conn.execute(
            """
            UPDATE crawler_profiles
            SET status = 'cooldown', rate_limit_hits = ?, cooldown_until = ?, last_error = ?, updated_at = ?
            WHERE profile_id = ?
            """,
            (hits, until_iso, reason[:200], now.isoformat(), profile_id),
        )
        conn.commit()
    finally:
        conn.close()

    # 寻找下一个健康备用账号
    next_status = get_scheduler_status(db_path)
    healthy = [p for p in next_status["profiles"] if p["status"] == "active"]
    healthy.sort(key=lambda p: (p["request_count"], p["profile_id"]))
    next_prof = healthy[0]["profile_id"] if healthy else "ALL_COOLDOWN_WAIT"

    conn = get_conn(db_path)
    try:
        conn.execute(
            """
            INSERT INTO rotation_events (from_profile, to_profile, reason, cooldown_sec, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (profile_id, next_prof, reason[:200], cooldown_sec, utc_now_iso()),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "ok": True,
        "limited_profile": profile_id,
        "cooldown_sec": cooldown_sec,
        "next_profile": next_prof if next_prof != "ALL_COOLDOWN_WAIT" else None,
        "all_in_cooldown": next_prof == "ALL_COOLDOWN_WAIT",
        "message": (
            f"{profile_id} 触发限流冷却 ({cooldown_sec}s) → 自动轮换至 {next_prof} 接力断点续采"
            if next_prof != "ALL_COOLDOWN_WAIT"
            else f"{profile_id} 触发限流冷却 ({cooldown_sec}s)，全部账号已冷却，进入全局安全退避"
        ),
    }


def reset_scheduler(db_path: str = DEFAULT_DB_PATH) -> dict[str, Any]:
    init_db(db_path)
    conn = get_conn(db_path)
    try:
        conn.execute("DELETE FROM crawler_profiles")
        conn.execute("DELETE FROM rotation_events")
        conn.commit()
        _ensure_default_profiles(conn)
    finally:
        conn.close()
    return get_scheduler_status(db_path)


def simulate_rotation_drill(db_path: str = DEFAULT_DB_PATH) -> dict[str, Any]:
    """
    一键演练：模拟 12 维切片采集过程中 profile_01、profile_02 依次触发 429 限流，
    验证自动轮换至 profile_02 → profile_03 接力完成剩余切片的完整防风控闭环。
    """
    reset_scheduler(db_path)
    events = []
    slices = [
        "star=five_star|sort=helpful",
        "star=five_star|sort=recent",
        "star=one_star|sort=helpful",
        "star=two_star|sort=helpful",
        "kw=qualität|sort=helpful",
        "kw=preis|sort=recent",
    ]
    for idx, sl in enumerate(slices, start=1):
        acq = acquire_profile(sl, db_path=db_path)
        events.append({"step": idx, "slice": sl, "assigned_profile": acq["profile_id"]})
        if idx in (2, 4) and acq["profile_id"]:
            rot = report_rate_limit(
                acq["profile_id"],
                reason=f"切片 {sl} 收到 HTTP 429 限流",
                base_cooldown_sec=180,
                db_path=db_path,
            )
            events.append({"step": idx, "rotation": rot["message"]})

    return {
        "ok": True,
        "drill_steps": events,
        "status": get_scheduler_status(db_path),
    }
