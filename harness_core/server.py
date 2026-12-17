"""
统一 Harness 平台 FastAPI 网关。

架构特点：
- 底座本身不包含任何具体业务路由或业务 import；
- 启动时通过 PluginRegistry 自动发现 plugins/*/ 并挂载各业务插件的 Tools、SKILL.md 与 REST Router；
- 全站统一 RBAC（PBKDF2-SHA256 + admin/operator 隔离，越权管理操作严格拦截 403）；
- 统一沙箱文件管理（严防 ../ 路径穿越）。
"""

from __future__ import annotations

import os
import sys
from typing import Any

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from harness_core.agent_engine import list_agent_history, run_harness_chat
from harness_core.auth import (
    authenticate_user,
    create_user,
    ensure_default_users,
    extract_token_from_request,
    list_users_safe,
    make_auth_dependencies,
    revoke_session_token,
)
from harness_core.config import get_harness_config, update_harness_config
from harness_core.db_core import DEFAULT_HARNESS_DB
from harness_core.dsh_sdk_client import detect_dsh_sdk_runtime, discover_mcp_servers_for_plugins
from harness_core.registry import DEFAULT_PLUGINS_DIR, PROJECT_ROOT, PluginRegistry
from harness_core.sandbox import (
    delete_sandbox_file,
    list_sandbox_files,
    read_sandbox_file_preview,
    write_sandbox_text_file,
)

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))


class LoginPayload(BaseModel):
    username: str
    password: str


class CreateUserPayload(BaseModel):
    username: str = Field(..., min_length=2, max_length=32)
    display_name: str = ""
    password: str = Field(..., min_length=6, max_length=64)
    role: str = "operator"


class HarnessConfigPayload(BaseModel):
    model: str
    reasoning_effort: str
    speed_mode: str
    runtime_engine: str | None = None
    enabled_skills: list[str] | None = None


class SandboxWritePayload(BaseModel):
    root: str = "workspace"
    filename: str
    content: str


class AgentChatPayload(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    runtime_engine: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    speed_mode: str | None = None
    enabled_skills: list[str] | None = None


def create_harness_app(
    harness_db_path: str = DEFAULT_HARNESS_DB,
    plugins_dir: str = DEFAULT_PLUGINS_DIR,
    sandbox_root: str = PROJECT_ROOT,
    plugin_context: dict[str, Any] | None = None,
) -> FastAPI:
    ensure_default_users(harness_db_path)

    app = FastAPI(
        title="跨境 AI 统一 Harness 底座平台 (v3.0)",
        description="基于 LangChain Deep Agents + 可插拔 SKILL.md 插件体系的跨境电商 AI 自动化底座",
        version="3.0.0",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    get_current_user, require_admin = make_auth_dependencies(lambda: harness_db_path)

    registry = PluginRegistry(plugins_dir=plugins_dir)
    ctx = dict(plugin_context or {})
    ctx.setdefault("sandbox_root", sandbox_root)
    ctx.setdefault("get_current_user", get_current_user)
    ctx.setdefault("require_admin", require_admin)
    registry.discover_and_load(context=ctx)

    app.state.registry = registry
    app.state.harness_db_path = harness_db_path
    app.state.sandbox_root = sandbox_root

    # 自动挂载所有插件暴露的业务 Router（底座零业务硬编码）
    for spec in registry.list_plugins():
        if spec.router is not None:
            app.include_router(spec.router)

    @app.get("/")
    def serve_desktop_ui():
        if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
            html_path = os.path.join(sys._MEIPASS, "harness_core", "static", "index.html")
        else:
            html_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "index.html")
        if not os.path.isfile(html_path):
            raise HTTPException(status_code=404, detail="前端界面文件缺失")
        return FileResponse(html_path, media_type="text/html; charset=utf-8")

    @app.get("/api/health")
    def health():
        return {
            "status": "ok",
            "plugins_loaded": [p.plugin_id for p in registry.list_plugins()],
            "tools_count": len(registry.get_all_tools()),
        }

    # ---------- RBAC 鉴权 ----------
    @app.post("/api/auth/login")
    def api_login(payload: LoginPayload, response: Response):
        session = authenticate_user(payload.username, payload.password, db_path=harness_db_path)
        if not session:
            raise HTTPException(status_code=401, detail="用户名或密码错误")
        response.set_cookie(
            key="harness_session",
            value=session["token"],
            httponly=True,
            samesite="lax",
            max_age=86400,
        )
        return session

    @app.post("/api/auth/logout")
    def api_logout(response: Response, user: dict[str, Any] = Depends(get_current_user)):
        response.delete_cookie("harness_session")
        return {"ok": True, "username": user["username"]}

    @app.get("/api/auth/me")
    def api_me(user: dict[str, Any] = Depends(get_current_user)):
        return user

    @app.get("/api/admin/users")
    def api_list_users(_: dict[str, Any] = Depends(require_admin)):
        return {"users": list_users_safe(db_path=harness_db_path)}

    @app.post("/api/admin/users")
    def api_create_user(payload: CreateUserPayload, _: dict[str, Any] = Depends(require_admin)):
        try:
            return create_user(
                username=payload.username,
                display_name=payload.display_name,
                password=payload.password,
                role=payload.role,
                db_path=harness_db_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ---------- Harness 底座配置与动态 Skill 注册中心 ----------
    @app.get("/api/harness/config")
    def api_get_harness_config(_: dict[str, Any] = Depends(get_current_user)):
        cfg = get_harness_config(db_path=harness_db_path)
        cfg["available_skills"] = [p.plugin_id for p in registry.list_plugins()]
        cfg["dsh_sdk_runtime"] = detect_dsh_sdk_runtime(PROJECT_ROOT)
        return cfg

    @app.put("/api/harness/config")
    def api_update_harness_config(payload: HarnessConfigPayload, admin: dict[str, Any] = Depends(require_admin)):
        try:
            cfg = update_harness_config(
                model=payload.model,
                reasoning_effort=payload.reasoning_effort,
                speed_mode=payload.speed_mode,
                updated_by=admin["username"],
                db_path=harness_db_path,
                runtime_engine=payload.runtime_engine,
                enabled_skills=payload.enabled_skills,
            )
            cfg["available_skills"] = [p.plugin_id for p in registry.list_plugins()]
            cfg["dsh_sdk_runtime"] = detect_dsh_sdk_runtime(PROJECT_ROOT)
            return cfg
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/harness/sdk/status")
    def api_sdk_status(_: dict[str, Any] = Depends(get_current_user)):
        cfg = get_harness_config(db_path=harness_db_path)
        enabled = cfg.get("enabled_skills") or None
        active_plugins = registry.list_plugins(enabled_skills=enabled)
        return {
            "dsh_sdk_runtime": detect_dsh_sdk_runtime(PROJECT_ROOT),
            "runtime_engine": cfg["runtime_engine"],
            "model": cfg["model"],
            "reasoning_effort": cfg["reasoning_effort"],
            "dsh_reasoning_effort": cfg["dsh_reasoning_effort"],
            "speed_mode": cfg["speed_mode"],
            "max_tokens": cfg["max_tokens"],
            "batch_size": cfg["batch_size"],
            "enabled_skills": [p.plugin_id for p in active_plugins],
            "tools_count": len(registry.get_all_tools(enabled_skills=enabled)),
            "mcp_servers": list(discover_mcp_servers_for_plugins(registry, enabled_skills=enabled).keys()),
        }

    @app.get("/api/harness/skills")
    def api_list_skills(_: dict[str, Any] = Depends(get_current_user)):
        cfg = get_harness_config(db_path=harness_db_path)
        active_ids = {p.plugin_id for p in registry.list_plugins(enabled_skills=cfg.get("enabled_skills") or None)}
        cards = registry.to_public_cards()
        for c in cards:
            c["enabled"] = c["skill_id"] in active_ids
        return {"skills": cards, "enabled_skills": list(active_ids)}

    # ---------- 沙箱文件管理（严防 ../ 穿越） ----------
    @app.get("/api/files/list")
    def api_list_files(root: str = "exports", _: dict[str, Any] = Depends(get_current_user)):
        try:
            return list_sandbox_files(root_key=root, base_dir=sandbox_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/files/preview")
    def api_preview_file(root: str = "exports", filename: str = "", _: dict[str, Any] = Depends(get_current_user)):
        try:
            return read_sandbox_file_preview(root_key=root, filename=filename, base_dir=sandbox_root)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))

    @app.post("/api/files/write")
    def api_write_file(payload: SandboxWritePayload, _: dict[str, Any] = Depends(get_current_user)):
        try:
            return write_sandbox_text_file(
                root_key=payload.root,
                filename=payload.filename,
                content=payload.content,
                base_dir=sandbox_root,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.delete("/api/files/delete")
    def api_delete_file(root: str = "workspace", filename: str = "", _: dict[str, Any] = Depends(require_admin)):
        try:
            deleted = delete_sandbox_file(root_key=root, filename=filename, base_dir=sandbox_root)
            return {"ok": deleted, "filename": filename}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    # ---------- 统一 Harness（DSH SDK / Deep Agents）对话入口 ----------
    @app.post("/api/agent/chat")
    def api_agent_chat(payload: AgentChatPayload, user: dict[str, Any] = Depends(get_current_user)):
        return run_harness_chat(
            username=user["username"],
            message=payload.message,
            registry=registry,
            harness_db_path=harness_db_path,
            sandbox_root=sandbox_root,
            runtime_engine_override=payload.runtime_engine,
            model_name_override=payload.model,
            reasoning_effort_override=payload.reasoning_effort,
            speed_mode_override=payload.speed_mode,
            enabled_skills_override=payload.enabled_skills,
        )

    @app.get("/api/agent/history")
    def api_agent_history(limit: int = 30, user: dict[str, Any] = Depends(get_current_user)):
        return {"messages": list_agent_history(username=user["username"], limit=limit, harness_db_path=harness_db_path)}

    return app


app = create_harness_app()
