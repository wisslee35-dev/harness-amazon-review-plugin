"""
项目三（mail-support）10 项确定性 LangChain Tool 工具集。
"""

from __future__ import annotations

import json
from typing import Any, Optional

from langchain_core.tools import tool

from plugins.mail_support.db import DEFAULT_MAIL_DB_PATH
from plugins.mail_support.drafter import (
    list_drafts_with_email,
    list_safe_stores,
    run_mail_polling_cycle,
    submit_draft_action,
)
from plugins.mail_support.imap_pool import record_store_imap_failure, reset_store_circuit
from plugins.mail_support.isolated_kb import (
    detect_buyer_language_detail,
    search_isolated_kb,
    upsert_kb_article,
)
from plugins.mail_support.media_pipeline import list_media_cache


def build_mail_support_tools(mail_db_path: str = DEFAULT_MAIL_DB_PATH) -> list[Any]:
    @tool
    def mail_list_stores_health() -> str:
        """零主凭证暴露地查看欧美各站点邮箱协议、IMAP/Graph 连接健康度与单店指数退避熔断状态。"""
        return json.dumps({"stores": list_safe_stores(db_path=mail_db_path)}, ensure_ascii=False)

    @tool
    def mail_run_polling_and_draft(allow_llm: bool = False) -> str:
        """执行一轮多店铺后台拉信与五段式 RAG 工单起草（自动跳过熔断冷却中的故障店铺）。"""
        return json.dumps(
            run_mail_polling_cycle(db_path=mail_db_path, allow_llm=allow_llm),
            ensure_ascii=False,
        )

    @tool
    def mail_list_drafts(
        store_id: Optional[str] = None,
        route_status: Optional[str] = None,
        review_status: Optional[str] = None,
    ) -> str:
        """查看工单草稿队列（支持按 store_id / route_status=AUTO_READY|NEEDS_HUMAN / review_status=PENDING|SENT|DISCARDED 过滤）。"""
        drafts = list_drafts_with_email(
            store_id=store_id,
            route_status=route_status,
            review_status=review_status,
            db_path=mail_db_path,
        )
        return json.dumps({"count": len(drafts), "drafts": drafts}, ensure_ascii=False)

    @tool
    def mail_review_draft(
        draft_id: int,
        action: str,
        operator: str = "agent_workbench",
        edited_body: Optional[str] = None,
    ) -> str:
        """在零凭证暴露隔离审发台执行草稿审发（SENT）或废弃（DISCARDED），并记录审计留痕。"""
        updated = submit_draft_action(
            draft_id=draft_id,
            action=action,
            operator=operator,
            edited_body=edited_body,
            db_path=mail_db_path,
        )
        return json.dumps({"ok": True, "draft": updated}, ensure_ascii=False)

    @tool
    def mail_detect_language_clean(raw_body: str) -> str:
        """先剥离平台英文系统注入块（Shopify/Amazon Metadata 与 SLA 尾注），再精准识别买家真实主导语种。"""
        return json.dumps(detect_buyer_language_detail(raw_body), ensure_ascii=False)

    @tool
    def mail_search_isolated_kb(
        store_id: str,
        category: str,
        query_text: str,
        top_k: int = 2,
    ) -> str:
        """按 store_id + category 强制硬隔离检索售后知识库（防止跨站点跨品类政策串台）。"""
        hits = search_isolated_kb(
            store_id=store_id,
            category=category,
            query_text=query_text,
            top_k=top_k,
            db_path=mail_db_path,
        )
        return json.dumps({"store_id": store_id, "category": category, "hits": hits}, ensure_ascii=False)

    @tool
    def mail_upsert_kb_article(
        store_id: str,
        category: str,
        lang: str,
        title: str,
        content: str,
    ) -> str:
        """在线热更新或新增指定店铺与品类的售后知识库条目，立即生效。"""
        art = upsert_kb_article(
            store_id=store_id,
            category=category,
            lang=lang,
            title=title,
            content=content,
            db_path=mail_db_path,
        )
        return json.dumps({"ok": True, "hot_reloaded": True, "article": art}, ensure_ascii=False)

    @tool
    def mail_inspect_media_cache() -> str:
        """查询多模态附件 SHA-256 内容哈希去重缓存明细（含 HEIC->JPEG 格式记录、清晰度分数与 PDF 订单号抽取结果）。"""
        items = list_media_cache(db_path=mail_db_path)
        return json.dumps({"count": len(items), "items": items}, ensure_ascii=False)

    @tool
    def mail_simulate_store_failure(store_id: str, error_msg: str = "IMAP socket EOF") -> str:
        """模拟单店 IMAP/Graph 断连故障，验证单店指数退避熔断（60s告警 -> 30m -> 60m -> 120m）且不影响其他站点。"""
        res = record_store_imap_failure(store_id=store_id, error_msg=error_msg, db_path=mail_db_path)
        return json.dumps(res, ensure_ascii=False)

    @tool
    def mail_reset_store_circuit(store_id: str) -> str:
        """手动恢复指定店铺的 IMAP 熔断冷却状态并清零连续失败计数。"""
        res = reset_store_circuit(store_id=store_id, db_path=mail_db_path)
        return json.dumps(res, ensure_ascii=False)

    return [
        mail_list_stores_health,
        mail_run_polling_and_draft,
        mail_list_drafts,
        mail_review_draft,
        mail_detect_language_clean,
        mail_search_isolated_kb,
        mail_upsert_kb_article,
        mail_inspect_media_cache,
        mail_simulate_store_failure,
        mail_reset_store_circuit,
    ]
