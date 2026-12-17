"""
轻量级本地 8015 端口 Chrome MV3 桥接服务（供独立运行的 FastMCP 进程按需自启）。

场景：
- 当用户仅启动 LAOWU AGI（stdio MCP）而未单独启动 desktop_app.py（8015）时，
  本模块自动在后台守护线程绑定 127.0.0.1:8015，使 Chrome MV3 扩展可以零配置轮询任务队列
  与一键回传评论入库；
- 若 8015 端口已被 desktop_app.py 占用，则安静跳过（共用同一份 SQLite 数据库）。
"""

from __future__ import annotations

import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from plugins.amazon_review.analyzer import run_incremental_extraction
from plugins.amazon_review.db import (
    DEFAULT_DB_PATH,
    claim_next_crawl_task,
    complete_crawl_task,
    create_crawl_task,
    get_crawl_task,
    ingest_reviews_batch,
    list_crawl_tasks,
    update_crawl_task_progress,
)
from plugins.amazon_review.playwright_crawler import parse_amazon_url_or_asin
from plugins.amazon_review.rate_limit_scheduler import report_rate_limit

_BRIDGE_LOCK = threading.Lock()
_BRIDGE_SERVER: ThreadingHTTPServer | None = None


def is_port_listening(host: str = "127.0.0.1", port: int = 8015, timeout: float = 0.25) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def _build_handler(db_path: str):
    class ChromeBridgeHandler(BaseHTTPRequestHandler):
        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length <= 0:
                return {}
            body = self.rfile.read(length).decode("utf-8", errors="ignore")
            return json.loads(body) if body.strip() else {}

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
            self.end_headers()

        def do_GET(self) -> None:
            path = urlparse(self.path).path.rstrip("/") or "/"
            if path in ("/", "/api/health"):
                self._send_json(200, {"ok": True, "service": "laowu-chrome-bridge", "port": 8015})
                return
            if path == "/api/crawl-tasks/next":
                task = claim_next_crawl_task(db_path=db_path)
                self._send_json(200, {"ok": True, "task": task})
                return
            if path == "/api/crawl-tasks":
                self._send_json(200, {"ok": True, "tasks": list_crawl_tasks(limit=15, db_path=db_path)})
                return
            m = re.match(r"^/api/crawl-tasks/([^/]+)$", path)
            if m:
                task = get_crawl_task(m.group(1), db_path=db_path)
                if not task:
                    self._send_json(404, {"ok": False, "detail": "task not found"})
                else:
                    self._send_json(200, {"ok": True, "task": task})
                return
            self._send_json(404, {"ok": False, "detail": f"unknown path: {path}"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path.rstrip("/")
            try:
                data = self._read_json()
            except json.JSONDecodeError as exc:
                self._send_json(400, {"ok": False, "detail": f"invalid json: {exc}"})
                return

            if path == "/api/ingest":
                reviews = data.get("reviews") or []
                if not reviews:
                    self._send_json(400, {"ok": False, "detail": "reviews 不能为空"})
                    return
                res = ingest_reviews_batch(
                    asin=str(data.get("asin", "")),
                    reviews=reviews,
                    site=str(data.get("site", "DE")),
                    title=str(data.get("title", "")),
                    total_ratings=int(data.get("total_ratings", 0) or 0),
                    star_distribution=data.get("star_distribution"),
                    category_schema=str(data.get("category_schema", "general")),
                    db_path=db_path,
                )
                run_incremental_extraction(
                    asin=str(data.get("asin", "")),
                    schema_name=str(data.get("category_schema", "general")),
                    db_path=db_path,
                )
                self._send_json(200, res)
                return

            if path == "/api/scheduler/report-limit":
                res = report_rate_limit(
                    profile_id=str(data.get("profile_id", "profile_01")),
                    reason=str(data.get("reason", "HTTP 429 / Login Wall")),
                    db_path=db_path,
                )
                self._send_json(200, res)
                return

            if path == "/api/crawl-tasks":
                try:
                    asin, site, domain = parse_amazon_url_or_asin(
                        str(data.get("url_or_asin", "")),
                        default_site=str(data.get("site", "") or "DE"),
                    )
                except ValueError as exc:
                    self._send_json(400, {"ok": False, "detail": str(exc)})
                    return
                task = create_crawl_task(
                    asin=asin,
                    site=site,
                    origin=f"https://www.{domain}",
                    keywords=data.get("keywords") or [],
                    max_pages_per_slice=int(data.get("max_pages_per_slice", 10) or 10),
                    db_path=db_path,
                )
                self._send_json(200, {"ok": True, "task": task})
                return

            m_prog = re.match(r"^/api/crawl-tasks/([^/]+)/progress$", path)
            if m_prog:
                task = update_crawl_task_progress(
                    task_id=m_prog.group(1),
                    collected_count=int(data.get("collected_count", 0) or 0),
                    slice_index=int(data.get("slice_index", 0) or 0),
                    total_slices=int(data.get("total_slices", 0) or 0),
                    status_text=str(data.get("status_text", "")),
                    last_error=str(data.get("last_error", "")),
                    db_path=db_path,
                )
                if not task:
                    self._send_json(404, {"ok": False, "detail": "task not found"})
                else:
                    self._send_json(200, {"ok": True, "task": task})
                return

            m_done = re.match(r"^/api/crawl-tasks/([^/]+)/complete$", path)
            if m_done:
                task = complete_crawl_task(
                    task_id=m_done.group(1),
                    status=str(data.get("status", "completed")),
                    collected_count=int(data.get("collected_count", 0) or 0),
                    slice_index=int(data.get("slice_index", 0) or 0),
                    total_slices=int(data.get("total_slices", 0) or 0),
                    status_text=str(data.get("status_text", "")),
                    last_error=str(data.get("last_error", "")),
                    db_path=db_path,
                )
                if not task:
                    self._send_json(404, {"ok": False, "detail": "task not found"})
                else:
                    self._send_json(200, {"ok": True, "task": task})
                return

            self._send_json(404, {"ok": False, "detail": f"unknown path: {path}"})

        def log_message(self, format: str, *args: Any) -> None:
            # 严禁向 stdout 写日志（MCP stdio 协议占用 stdout！）
            return

    return ChromeBridgeHandler


def ensure_chrome_bridge_started(
    host: str = "127.0.0.1",
    port: int = 8015,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """确保本地 8015 桥接端口可用；若已被主工作台占用则直接复用。"""
    global _BRIDGE_SERVER
    with _BRIDGE_LOCK:
        if _BRIDGE_SERVER is not None:
            return {"ok": True, "mode": "embedded_bridge", "url": f"http://{host}:{port}"}
        if is_port_listening(host, port):
            return {"ok": True, "mode": "existing_server", "url": f"http://{host}:{port}"}
        try:
            srv = ThreadingHTTPServer((host, port), _build_handler(db_path))
            srv.daemon_threads = True
            t = threading.Thread(target=srv.serve_forever, name="laowu-chrome-bridge", daemon=True)
            t.start()
            _BRIDGE_SERVER = srv
            return {"ok": True, "mode": "embedded_bridge", "url": f"http://{host}:{port}"}
        except OSError as exc:
            return {"ok": False, "mode": "bind_failed", "error": str(exc)}
