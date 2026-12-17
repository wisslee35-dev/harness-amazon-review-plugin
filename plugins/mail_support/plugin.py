"""
多语种跨境 AI 邮件客服与工单草稿插件注册入口（零改动 Harness 底座自动热挂载）。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from harness_core.registry import PluginSpec, SkillMetadata
from plugins.mail_support.db import DEFAULT_MAIL_DB_PATH, ensure_mail_db, init_mail_database
from plugins.mail_support.drafter import (
    list_drafts_with_email,
    list_review_audit_log,
    list_safe_stores,
    run_mail_polling_cycle,
    submit_draft_action,
)
from plugins.mail_support.imap_pool import record_store_imap_failure, reset_store_circuit
from plugins.mail_support.isolated_kb import (
    detect_buyer_language_detail,
    list_kb_articles,
    search_isolated_kb,
    upsert_kb_article,
)
from plugins.mail_support.media_pipeline import list_media_cache
from plugins.mail_support.tools import build_mail_support_tools


class DraftActionPayload(BaseModel):
    draft_id: int
    action: str  # SENT | DISCARDED
    edited_body: str | None = None


class KbUpsertPayload(BaseModel):
    store_id: str
    category: str
    lang: str
    title: str
    content: str


class StoreCircuitPayload(BaseModel):
    store_id: str
    error_msg: str = "IMAP connection reset by peer"


class LanguageCleanPayload(BaseModel):
    raw_body: str


def _make_mail_fallback(mail_db_path: str):
    def _fallback(message: str) -> dict[str, Any] | None:
        if not any(
            k in message
            for k in ("邮件", "客服", "工单", "草稿", "IMAP", "imap", "熔断", "多语种", "德语", "附件", "审发")
        ):
            return None
        res = run_mail_polling_cycle(db_path=mail_db_path, allow_llm=False)
        drafts = list_drafts_with_email(db_path=mail_db_path)
        stores = list_safe_stores(db_path=mail_db_path)
        return {
            "reply": (
                f"【离线确定性邮件客服模式】当前共接入 `{len(stores)}` 个欧美站点邮箱（零主凭证暴露）；"
                f"本轮新起草 `{res['drafted_count']}` 封工单（高置信自动放行 `{res['auto_ready_count']}` / "
                f"强制转人工 `{res['needs_human_count']}`，熔断跳过 `{len(res['skipped_by_circuit_breaker'])}`），"
                f"草稿队列累计 `{len(drafts)}` 条。"
            ),
            "tool_trace": [
                {"tool": "mail_list_stores_health", "args": {}, "result_summary": f"站点 {len(stores)} 个"},
                {
                    "tool": "mail_run_polling_and_draft",
                    "args": {"allow_llm": False},
                    "result_summary": f"新起草 {res['drafted_count']} 条",
                },
            ],
        }

    return _fallback


def register_plugin(context: dict[str, Any], skill_meta: SkillMetadata) -> PluginSpec:
    mail_db_path = context.get("mail_db_path", DEFAULT_MAIL_DB_PATH)
    ensure_mail_db(mail_db_path)

    get_current_user = context.get("get_current_user")
    require_admin = context.get("require_admin")

    tools = build_mail_support_tools(mail_db_path=mail_db_path)

    router = APIRouter(prefix="/api/plugins/mail-support", tags=["plugin:mail-support"])
    auth_deps = [Depends(get_current_user)] if callable(get_current_user) else []
    admin_deps = [Depends(require_admin)] if callable(require_admin) else auth_deps

    @router.get("/overview", dependencies=auth_deps)
    def api_overview():
        """零主邮箱凭证暴露概览接口：严禁返回 auth_secret。"""
        return {
            "stores": list_safe_stores(db_path=mail_db_path),
            "drafts": list_drafts_with_email(db_path=mail_db_path),
            "kb_articles": list_kb_articles(db_path=mail_db_path),
            "media_cache": list_media_cache(db_path=mail_db_path),
            "audit_log": list_review_audit_log(limit=20, db_path=mail_db_path),
        }

    @router.post("/poll", dependencies=auth_deps)
    def api_poll(allow_llm: bool = False):
        return run_mail_polling_cycle(db_path=mail_db_path, allow_llm=allow_llm)

    @router.get("/drafts", dependencies=auth_deps)
    def api_drafts(
        store_id: str | None = None,
        route_status: str | None = None,
        review_status: str | None = None,
    ):
        items = list_drafts_with_email(
            store_id=store_id,
            route_status=route_status,
            review_status=review_status,
            db_path=mail_db_path,
        )
        return {"count": len(items), "drafts": items}

    if callable(get_current_user):

        @router.post("/draft/action")
        def api_draft_action(payload: DraftActionPayload, user: dict[str, Any] = Depends(get_current_user)):
            try:
                draft = submit_draft_action(
                    draft_id=payload.draft_id,
                    action=payload.action,
                    operator=str(user.get("username", "operator")),
                    edited_body=payload.edited_body,
                    db_path=mail_db_path,
                )
                return {"ok": True, "draft": draft}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

    else:

        @router.post("/draft/action")
        def api_draft_action_noauth(payload: DraftActionPayload):
            try:
                draft = submit_draft_action(
                    draft_id=payload.draft_id,
                    action=payload.action,
                    operator="operator",
                    edited_body=payload.edited_body,
                    db_path=mail_db_path,
                )
                return {"ok": True, "draft": draft}
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/language/detect", dependencies=auth_deps)
    def api_detect_language(payload: LanguageCleanPayload):
        return detect_buyer_language_detail(payload.raw_body)

    @router.get("/kb/search", dependencies=auth_deps)
    def api_kb_search(store_id: str, category: str, q: str, top_k: int = 2):
        hits = search_isolated_kb(
            store_id=store_id,
            category=category,
            query_text=q,
            top_k=top_k,
            db_path=mail_db_path,
        )
        return {"store_id": store_id, "category": category, "hits": hits}

    @router.post("/kb/upsert", dependencies=auth_deps)
    def api_kb_upsert(payload: KbUpsertPayload):
        art = upsert_kb_article(
            store_id=payload.store_id,
            category=payload.category,
            lang=payload.lang,
            title=payload.title,
            content=payload.content,
            db_path=mail_db_path,
        )
        return {"ok": True, "hot_reloaded": True, "article": art}

    @router.get("/media-cache", dependencies=auth_deps)
    def api_media_cache():
        items = list_media_cache(db_path=mail_db_path)
        return {"count": len(items), "items": items}

    @router.post("/store/fail", dependencies=admin_deps)
    def api_store_fail(payload: StoreCircuitPayload):
        try:
            return record_store_imap_failure(
                store_id=payload.store_id,
                error_msg=payload.error_msg,
                db_path=mail_db_path,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/store/recover", dependencies=admin_deps)
    def api_store_recover(payload: StoreCircuitPayload):
        try:
            return reset_store_circuit(store_id=payload.store_id, db_path=mail_db_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/reset-demo", dependencies=admin_deps)
    def api_reset_demo():
        return init_mail_database(db_path=mail_db_path, reset=True)

    return PluginSpec(
        plugin_id=skill_meta.skill_id,
        name=skill_meta.name,
        description=skill_meta.description,
        skill=skill_meta,
        tools=tools,
        router=router,
        fallback_handler=_make_mail_fallback(mail_db_path),
        status="active",
    )
