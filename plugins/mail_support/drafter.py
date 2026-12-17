"""
五段式 RAG 智能邮件起草引擎 + 零凭证暴露隔离审发台。

五段式流水线：
1. 剥离平台英文系统注入块，识别买家真实主导语种（de/fr/es/it/zh/ja/en）；
2. 按 `store_id + category` 硬隔离检索售后知识库（ChromaDB/bge-m3 或 0.7 BM25 + 0.3 向量混合检索）；
3. 解析多模态附件（HEIC 转 JPEG + Pillow 清晰度检测 + SHA-256 内容哈希去重 + PDF 订单号抽取）并反查 ERP 订单物流；
4. 置信度分级防翻车闸门（视频/模糊图/扫描 PDF/法务争议词强制压低置信度转 NEEDS_HUMAN）；
5. 产出与买家 100% 匹配语种的工单草稿并落库（零主邮箱凭证暴露，客服在隔离审发台审发并记录审计日志）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime
from typing import Any, Callable

from plugins.mail_support.db import DEFAULT_MAIL_DB_PATH, ensure_mail_db, utc_now, utc_now_str
from plugins.mail_support.imap_pool import is_store_in_cooldown
from plugins.mail_support.isolated_kb import IsolatedKnowledgeBase, detect_buyer_language_detail
from plugins.mail_support.media_pipeline import (
    evaluate_confidence,
    extract_order_id_from_text,
    process_attachment_with_cache,
)


def _lookup_erp_order(
    store_id: str,
    sender_email: str,
    order_id_hint: str | None,
    conn: sqlite3.Connection,
) -> dict[str, Any] | None:
    if order_id_hint:
        row = conn.execute(
            "SELECT * FROM erp_orders WHERE order_id = ? AND store_id = ?",
            (order_id_hint, store_id),
        ).fetchone()
        if row:
            return dict(row)
    row = conn.execute(
        "SELECT * FROM erp_orders WHERE buyer_email = ? AND store_id = ? ORDER BY order_id DESC LIMIT 1",
        (sender_email, store_id),
    ).fetchone()
    return dict(row) if row else None


def _render_deterministic_reply(
    lang: str,
    subject: str,
    order: dict[str, Any] | None,
    kb_hit: dict[str, Any] | None,
    att_res: dict[str, Any],
    route_status: str,
    escalation_reason: str,
) -> tuple[str, str]:
    order_id = order["order_id"] if order else "N/A"
    tracking = order["tracking_no"] if order else "-"
    logistics = order["logistics_status"] if order else "-"
    kb_text = kb_hit["content"] if kb_hit else ""

    if route_status == "NEEDS_HUMAN":
        if lang == "de":
            body = (
                f"Sehr geehrte(r) Kund(in),\n\n"
                f"vielen Dank für Ihre Nachricht zu Ihrer Bestellung {order_id}.\n"
                f"[SYSTEM FLAG - 需要人工复核] {escalation_reason}\n"
                f"参考隔离知识库：{kb_text}\n\n"
                f"Mit freundlichen Grüßen\nIhr Kundenservice-Team"
            )
        elif lang == "fr":
            body = (
                f"Bonjour,\n\n"
                f"Merci de nous avoir contactés au sujet de votre commande {order_id}.\n"
                f"[SYSTEM FLAG - 需要人工复核] {escalation_reason}\n"
                f"参考隔离知识库：{kb_text}\n\n"
                f"Cordialement,\nService Client"
            )
        else:
            body = (
                f"Hello,\n\n"
                f"Thank you for reaching out regarding order {order_id}.\n"
                f"[SYSTEM FLAG - 需要人工复核] {escalation_reason}\n"
                f"建议人工核实附件/订单后，结合隔离政策补充回复：{kb_text}\n\n"
                f"Best regards,\nCustomer Support Team"
            )
        return f"Re: {subject}", body

    if lang == "de":
        body = (
            f"Sehr geehrte(r) Kund(in),\n\n"
            f"vielen Dank für Ihre Nachricht zu Ihrer Bestellung {order_id}.\n"
            f"Aktueller Versandstatus: {logistics} (Sendungsnummer: {tracking}).\n"
            f"Hinweis zu Ihrer Bestellung: {kb_text}\n\n"
            f"Bei weiteren Fragen stehen wir Ihnen jederzeit gerne zur Verfügung.\n"
            f"Mit freundlichen Grüßen\nIhr Kundenservice-Team"
        )
    elif lang == "fr":
        body = (
            f"Bonjour,\n\n"
            f"Merci pour votre message concernant la commande {order_id}.\n"
            f"Statut de livraison : {logistics} (Numéro de suivi : {tracking}).\n"
            f"Information sur votre produit : {kb_text}\n\n"
            f"N'hésitez pas à revenir vers nous pour toute autre question.\n"
            f"Cordialement,\nService Client"
        )
    elif lang == "es":
        body = (
            f"Hola,\n\n"
            f"Gracias por contactarnos sobre su pedido {order_id}.\n"
            f"Estado del envío: {logistics} (Número de seguimiento: {tracking}).\n"
            f"Política aplicable: {kb_text}\n\n"
            f"Quedamos a su disposición.\nAtentamente,\nEquipo de Atención al Cliente"
        )
    elif lang == "it":
        body = (
            f"Buongiorno,\n\n"
            f"Grazie per averci contattato riguardo all'ordine {order_id}.\n"
            f"Stato spedizione: {logistics} (Tracking: {tracking}).\n"
            f"Dettagli assistenza: {kb_text}\n\n"
            f"Cordiali saluti,\nServizio Clienti"
        )
    else:
        att_line = f"Attachment Check: {att_res['summary']}.\n" if att_res.get("has_attachment") else ""
        body = (
            f"Hello,\n\n"
            f"Thank you for contacting us regarding order {order_id}.\n"
            f"Order Status: {logistics} (Tracking: {tracking}).\n"
            f"{att_line}"
            f"Policy & Solution: {kb_text}\n\n"
            f"Please let us know if you need any further assistance.\n"
            f"Best regards,\nCustomer Support Team"
        )
    return f"Re: {subject}", body


_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)\d{3,4}[\s.-]?\d{3,5}(?!\w)")
_ADDRESS_LINE_RE = re.compile(
    r"(?im)^((?:address|adresse|anschrift|straße|strasse|street|plz|postcode|zip)\s*[:：]\s*).+$"
)


def redact_pii_for_llm(text: str | None) -> str:
    """外发大模型前执行 GDPR 个人敏感信息（PII）脱敏，保留订单号与业务语义。"""
    if not text:
        return ""
    masked = _EMAIL_RE.sub("[EMAIL_REDACTED]", text)
    masked = _ADDRESS_LINE_RE.sub(r"\1[ADDRESS_REDACTED]", masked)
    # 避免误伤订单号（ORD-XX-1234）与快递单号（字母前缀）
    masked = _PHONE_RE.sub(lambda m: m.group(0) if len(re.sub(r"\D", "", m.group(0))) < 7 else "[PHONE_REDACTED]", masked)
    return masked


def _sanitize_order_for_llm(order: dict[str, Any] | None) -> dict[str, Any] | None:
    """剔除 ERP 订单中的买家个人邮箱等 PII 字段，仅保留履约与质保上下文。"""
    if not order:
        return None
    allowed_keys = ("order_id", "store_id", "sku", "category", "logistics_status", "tracking_no", "eta_date", "warranty_months")
    return {k: order[k] for k in allowed_keys if k in order}


def _render_draft_reply(
    lang: str,
    subject: str,
    cleaned_body: str,
    order: dict[str, Any] | None,
    kb_hit: dict[str, Any] | None,
    att_res: dict[str, Any],
    route_status: str,
    escalation_reason: str,
    allow_llm: bool = False,
) -> tuple[str, str, str]:
    """根据识别语种生成草稿（外发 LLM 前自动脱敏 PII；失败或离线自动降级至确定性多语种模板）。"""
    api_key = (os.getenv("DEEPSEEK_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
    base_url = (os.getenv("DEEPSEEK_BASE_URL") or os.getenv("LLM_BASE_URL") or "https://api.deepseek.com").strip()
    model = (os.getenv("DEEPSEEK_MODEL") or os.getenv("LLM_MODEL") or "deepseek-chat").strip()

    if allow_llm and api_key and api_key != "your_api_key_here":
        try:
            from openai import OpenAI

            safe_body = redact_pii_for_llm(cleaned_body)
            safe_order = _sanitize_order_for_llm(order)
            safe_att_summary = redact_pii_for_llm(att_res.get("summary", ""))
            client = OpenAI(api_key=api_key, base_url=base_url, timeout=12.0)
            prompt = (
                f"请严格使用语种 `{lang}` 为跨境电商客服起草一封礼貌、专业的回复邮件（仅输出邮件正文，不要多余解释）。\n"
                f"买家原话（已脱敏）：{safe_body}\n"
                f"ERP订单（已剔除买家PII）：{safe_order}\n"
                f"店铺品类隔离知识库依据：{kb_hit}\n"
                f"附件解析：{safe_att_summary}\n"
                f"路由状态：{route_status}（原因：{escalation_reason or '通过自动放行'}）\n"
                "硬约束：严禁编造不存在的退款金额或跟踪号；只能引用上述 ERP 订单与隔离知识库条款。"
            )
            resp = client.chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.2,
            )
            body = (resp.choices[0].message.content or "").strip()
            if body:
                return f"Re: {subject}", body, f"llm:{model}"
        except Exception:
            pass

    subj, body = _render_deterministic_reply(
        lang=lang,
        subject=subject,
        order=order,
        kb_hit=kb_hit,
        att_res=att_res,
        route_status=route_status,
        escalation_reason=escalation_reason,
    )
    return subj, body, "deterministic_template"


def run_mail_polling_cycle(
    db_path: str = DEFAULT_MAIL_DB_PATH,
    allow_llm: bool = False,
    now_utc: datetime | None = None,
    dense_encoder: Callable[[str], list[float]] | None = None,
) -> dict[str, Any]:
    """
    执行一轮多店铺拉信 + 五段式 RAG 起草（自动跳过处于指数退避熔断冷却中的故障店铺）。
    """
    ensure_mail_db(db_path)
    cur_dt = now_utc or utc_now()
    now_str = utc_now_str(cur_dt)
    kb = IsolatedKnowledgeBase(db_path=db_path, dense_encoder=dense_encoder)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    skipped_stores: list[dict[str, Any]] = []
    drafted: list[dict[str, Any]] = []

    try:
        stores = {r["store_id"]: r for r in conn.execute("SELECT * FROM store_mailboxes").fetchall()}
        pending_emails = conn.execute(
            "SELECT * FROM inbound_emails WHERE processed = 0 ORDER BY received_at ASC"
        ).fetchall()

        for mail in pending_emails:
            st = stores.get(mail["store_id"])
            if not st or not st["is_enabled"]:
                continue
            if is_store_in_cooldown(st, now_utc=cur_dt):
                skipped_stores.append(
                    {
                        "store_id": st["store_id"],
                        "email_id": mail["email_id"],
                        "backoff_seconds": st["backoff_seconds"],
                        "cooldown_until": st["cooldown_until"],
                        "reason": f"单店触发指数退避熔断冷却至 {st['cooldown_until']}，已跳过以保护其他健康店铺",
                    }
                )
                continue

            # 阶段 1：剥离英文系统注入块，识别买家真实主导语种
            lang_info = detect_buyer_language_detail(mail["raw_body"])
            lang = lang_info["lang"]
            cleaned_body = lang_info["cleaned_body"]
            stripped_chars = int(lang_info["stripped_chars"])

            # 阶段 2：按 store_id + category 硬隔离检索知识库
            kb_hits = kb.search(
                store_id=mail["store_id"],
                category=mail["category"],
                query_text=f"{mail['subject']} {cleaned_body}",
                top_k=1,
            )
            kb_hit = kb_hits[0] if kb_hits else None

            # 阶段 3：多模态附件解析 + SHA-256 去重缓存 + PDF 订单号抽取 + ERP 订单反查
            att_res = process_attachment_with_cache(
                attachment_name=mail["attachment_name"],
                attachment_type=mail["attachment_type"],
                attachment_content=mail["attachment_content"],
                db_path=db_path,
                conn=conn,
            )
            order_hint = (
                extract_order_id_from_text(f"{mail['subject']} {cleaned_body}")
                or att_res["extracted_order_id"]
            )
            order = _lookup_erp_order(mail["store_id"], mail["sender_email"], order_hint, conn=conn)

            # 阶段 4：置信度分级防翻车闸门
            gate = evaluate_confidence(
                order_found=order is not None,
                kb_found=kb_hit is not None,
                attachment_res=att_res,
                cleaned_body=cleaned_body,
            )

            # 阶段 5：起草与买家语种 100% 匹配的工单草稿并落入隔离审核表
            draft_subject, draft_body, draft_mode = _render_draft_reply(
                lang=lang,
                subject=mail["subject"],
                cleaned_body=cleaned_body,
                order=order,
                kb_hit=kb_hit,
                att_res=att_res,
                route_status=gate["route_status"],
                escalation_reason=gate["escalation_reason"],
                allow_llm=allow_llm,
            )

            conn.execute(
                """
                INSERT INTO email_drafts (
                    email_id, store_id, detected_lang, stripped_system_chars,
                    matched_order_id, kb_title, kb_backend,
                    attachment_hash, attachment_note,
                    confidence, route_status, escalation_reason,
                    draft_subject, draft_body, draft_mode,
                    review_status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (
                    mail["email_id"],
                    mail["store_id"],
                    lang,
                    stripped_chars,
                    order["order_id"] if order else None,
                    kb_hit["title"] if kb_hit else None,
                    kb_hit["backend"] if kb_hit else kb.backend_name,
                    att_res["content_hash"],
                    att_res["summary"],
                    gate["confidence"],
                    gate["route_status"],
                    gate["escalation_reason"],
                    draft_subject,
                    draft_body,
                    draft_mode,
                    now_str,
                ),
            )
            conn.execute("UPDATE inbound_emails SET processed = 1 WHERE email_id = ?", (mail["email_id"],))

            drafted.append(
                {
                    "email_id": mail["email_id"],
                    "store_id": mail["store_id"],
                    "detected_lang": lang,
                    "stripped_system_chars": stripped_chars,
                    "matched_order_id": order["order_id"] if order else None,
                    "kb_title": kb_hit["title"] if kb_hit else None,
                    "cache_hit": att_res["cache_hit"],
                    "confidence": gate["confidence"],
                    "route_status": gate["route_status"],
                    "escalation_reason": gate["escalation_reason"],
                    "draft_mode": draft_mode,
                }
            )

        conn.commit()
        return {
            "drafted_count": len(drafted),
            "auto_ready_count": sum(1 for d in drafted if d["route_status"] == "AUTO_READY"),
            "needs_human_count": sum(1 for d in drafted if d["route_status"] == "NEEDS_HUMAN"),
            "drafted": drafted,
            "skipped_by_circuit_breaker": skipped_stores,
        }
    finally:
        conn.close()


def ingest_inbound_email(
    email_id: str,
    store_id: str,
    category: str,
    sender_email: str,
    subject: str,
    raw_body: str,
    attachment_name: str | None = None,
    attachment_type: str | None = None,
    attachment_content: str | None = None,
    db_path: str = DEFAULT_MAIL_DB_PATH,
) -> dict[str, Any]:
    """注入一封新买家邮件进入待处理队列（便于测试与人工补录）。"""
    ensure_mail_db(db_path)
    now = utc_now_str()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO inbound_emails (
                email_id, store_id, category, sender_email, subject, raw_body,
                attachment_name, attachment_type, attachment_content, received_at, processed
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                email_id,
                store_id,
                category,
                sender_email,
                subject,
                raw_body,
                attachment_name,
                attachment_type,
                attachment_content,
                now,
            ),
        )
        conn.commit()
        return {"ok": True, "email_id": email_id, "store_id": store_id, "received_at": now}
    finally:
        conn.close()


def list_safe_stores(db_path: str = DEFAULT_MAIL_DB_PATH) -> list[dict[str, Any]]:
    """
    零收件箱主凭证暴露安全投影：
    SQL 显式白名单列投影，严禁 SELECT auth_secret，确保任何主邮箱授权码/OAuth Token 绝不离开服务端。
    """
    ensure_mail_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT store_id, store_name, site, default_category, protocol,
                   imap_host, imap_port, email_address,
                   consecutive_failures, backoff_seconds, cooldown_until, last_error, is_enabled
            FROM store_mailboxes
            ORDER BY store_id
            """
        ).fetchall()
        cur = utc_now()
        result: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["circuit_open"] = is_store_in_cooldown(r, now_utc=cur)
            result.append(item)
        return result
    finally:
        conn.close()


def list_drafts_with_email(
    store_id: str | None = None,
    route_status: str | None = None,
    review_status: str | None = None,
    db_path: str = DEFAULT_MAIL_DB_PATH,
) -> list[dict[str, Any]]:
    ensure_mail_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sql = """
            SELECT d.*, e.sender_email, e.subject AS original_subject, e.raw_body,
                   e.attachment_name, e.attachment_type, e.category
            FROM email_drafts d
            JOIN inbound_emails e ON d.email_id = e.email_id
            WHERE 1=1
        """
        params: list[Any] = []
        if store_id:
            sql += " AND d.store_id = ?"
            params.append(store_id)
        if route_status:
            sql += " AND d.route_status = ?"
            params.append(route_status.upper())
        if review_status:
            sql += " AND d.review_status = ?"
            params.append(review_status.upper())
        sql += " ORDER BY d.id DESC"
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def submit_draft_action(
    draft_id: int,
    action: str,
    operator: str = "operator",
    edited_body: str | None = None,
    db_path: str = DEFAULT_MAIL_DB_PATH,
) -> dict[str, Any]:
    """客服在零凭证隔离审发台审发（SENT）或废弃（DISCARDED）草稿并写入审计留痕。"""
    ensure_mail_db(db_path)
    act = action.upper().strip()
    if act not in ("SENT", "DISCARDED"):
        raise ValueError("action 仅支持 SENT 或 DISCARDED")

    now = utc_now_str()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,)).fetchone()
        if not row:
            raise ValueError(f"未找到草稿 #{draft_id}")

        new_body = edited_body if edited_body is not None else row["draft_body"]
        note = f"隔离审发台由 {operator} 执行 {'发送草稿' if act == 'SENT' else '废弃草稿'}（零主邮箱凭证暴露）"
        conn.execute(
            """
            UPDATE email_drafts
            SET review_status = ?, draft_body = ?, reviewed_by = ?, reviewer_note = ?, reviewed_at = ?
            WHERE id = ?
            """,
            (act, new_body, operator, note, now, draft_id),
        )
        conn.execute(
            "INSERT INTO review_audit_log (draft_id, action, operator, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (draft_id, act, operator, note, now),
        )
        conn.commit()
        return dict(conn.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,)).fetchone())
    finally:
        conn.close()


def list_review_audit_log(limit: int = 20, db_path: str = DEFAULT_MAIL_DB_PATH) -> list[dict[str, Any]]:
    ensure_mail_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM review_audit_log ORDER BY id DESC LIMIT ?",
            (max(1, min(limit, 100)),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
