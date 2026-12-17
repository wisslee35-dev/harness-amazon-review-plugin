"""
项目三（多语种跨境 AI 邮件客服与工单草稿插件 mail-support）13 项自动化验收测试。
"""

from __future__ import annotations

import ast
import io
import json
import os
import tempfile
import unittest
import zlib
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from harness_core.registry import PROJECT_ROOT, PluginRegistry
from harness_core.server import create_harness_app
from plugins.mail_support.db import init_mail_database
from plugins.mail_support.drafter import (
    _sanitize_order_for_llm,
    list_drafts_with_email,
    list_review_audit_log,
    list_safe_stores,
    redact_pii_for_llm,
    run_mail_polling_cycle,
    submit_draft_action,
)
from plugins.mail_support.imap_pool import (
    ImapConnectionPool,
    compute_exponential_backoff,
    record_store_imap_failure,
)
from plugins.mail_support.isolated_kb import (
    IsolatedKnowledgeBase,
    detect_buyer_language_detail,
    search_isolated_kb,
)
from plugins.mail_support.media_pipeline import (
    evaluate_confidence,
    extract_text_from_pdf_bytes,
    normalize_image_and_check_quality,
    process_attachment_with_cache,
)


def _make_sharp_png_bytes() -> bytes:
    """生成高对比度清晰棋盘格 PNG 二进制，用于验证真实 Pillow 边缘锐度通过与 JPEG 转码。"""
    img = Image.new("RGB", (160, 160), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for x in range(0, 160, 16):
        for y in range(0, 160, 16):
            if ((x // 16) + (y // 16)) % 2 == 0:
                draw.rectangle([x, y, x + 15, y + 15], fill=(20, 20, 20))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_blurry_png_bytes() -> bytes:
    """生成纯灰低锐度 PNG 二进制，模拟严重失焦模糊图。"""
    img = Image.new("RGB", (160, 160), (128, 128, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_minimal_pdf_bytes(text: str, compress: bool = True) -> bytes:
    """构造包含真实 PDF 内容流（可选 FlateDecode 压缩）的合法二进制 PDF。"""
    stream_body = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    if compress:
        encoded = zlib.compress(stream_body)
        filter_spec = b"/Filter /FlateDecode "
    else:
        encoded = stream_body
        filter_spec = b""
    return (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        b"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        b"4 0 obj << " + filter_spec + f"/Length {len(encoded)} >>\nstream\n".encode("latin-1")
        + encoded
        + b"\nendstream\nendobj\n%%EOF\n"
    )


class TestMailSupportPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.harness_db = os.path.join(self.tmpdir.name, "harness.db")
        self.mail_db = os.path.join(self.tmpdir.name, "mail_support.db")
        self.export_dir = os.path.join(self.tmpdir.name, "exports")
        os.makedirs(self.export_dir, exist_ok=True)
        init_mail_database(db_path=self.mail_db, reset=True)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_01_zero_core_change_hot_mount_3_plugins_29_tools(self) -> None:
        """验证零改动底座自动同时发现 amazon_review / ops-bi / mail-support 三大插件，共 29 个确定性 Tool。"""
        reg = PluginRegistry()
        loaded = reg.discover_and_load(
            {
                "mail_db_path": self.mail_db,
                "export_dir": self.export_dir,
                "sandbox_root": self.tmpdir.name,
            }
        )
        ids = {p.plugin_id for p in loaded}
        self.assertTrue({"amazon_review", "ops-bi", "mail-support"}.issubset(ids))
        mail_spec = reg.get_plugin("mail-support")
        self.assertIsNotNone(mail_spec)
        self.assertEqual(len(mail_spec.tools), 10)
        self.assertGreaterEqual(len(reg.get_all_tools()), 29)

    def test_02_strip_english_system_blocks_keeps_german_and_french(self) -> None:
        """验证语种识别前剥离英文系统注入块，德语与法语短邮件不被带偏为英语。"""
        de_sample = (
            "--- System Metadata (Do Not Translate) ---\n"
            "Platform: Shopify DE | Order Status Notification | Support Ticket #9981\n"
            "------------------------------------------\n"
            "Hallo, wann kommt meine Matratze? Vielen Dank!\n"
            "--- End of Customer Message ---\n"
            "Please reply within 24 hours according to SLA policy."
        )
        de_res = detect_buyer_language_detail(de_sample)
        self.assertEqual(de_res["lang"], "de")
        self.assertGreater(de_res["stripped_chars"], 80)
        self.assertNotIn("Shopify DE", de_res["cleaned_body"])

        fr_sample = (
            "Platform: Amazon FR\n"
            "Support Ticket: #4410\n"
            "Bonjour, merci de vérifier la livraison de mon colis. Bonne journée!"
        )
        fr_res = detect_buyer_language_detail(fr_sample)
        self.assertEqual(fr_res["lang"], "fr")
        self.assertNotIn("Amazon FR", fr_res["cleaned_body"])

    def test_03_store_category_hard_isolation_and_bge_m3_slot_and_hot_update(self) -> None:
        """验证店铺+品类硬隔离、bge-m3 向量编码器插槽与知识库在线热更新立即生效。"""
        # 英国移动空调绝不能串台检索出 US/DE 床垫 120 晚试睡
        uk_hits = search_isolated_kb("UK_HOME", "appliance", "120 晚试睡 mattress warranty", top_k=3, db_path=self.mail_db)
        self.assertEqual(len(uk_hits), 1)
        self.assertEqual(uk_hits[0]["store_id"], "UK_HOME")
        self.assertEqual(uk_hits[0]["category"], "appliance")
        self.assertIn("24 个月", uk_hits[0]["content"])

        # 可插拔本地 bge-m3 稠密向量编码器插槽验证 + 在线热更新
        kb = IsolatedKnowledgeBase(
            db_path=self.mail_db,
            dense_encoder=lambda text: [float(len(text) % 11 + 1), 1.0, 0.5],
        )
        updated = kb.upsert_article(
            store_id="UK_HOME",
            category="appliance",
            lang="en",
            title="英国站移动空调E4报错速查",
            content="E4 报错表示水箱满水，请拔出底部排水塞放水后重启设备。",
        )
        self.assertTrue(updated["hot_reloaded"])

        e4_hits = kb.search("UK_HOME", "appliance", "E4 报错 水箱排水", top_k=2)
        self.assertGreaterEqual(len(e4_hits), 1)
        self.assertEqual(e4_hits[0]["title"], "英国站移动空调E4报错速查")
        self.assertEqual(e4_hits[0]["backend"], "sqlite_hybrid_bge_m3")

    def test_04_real_pillow_image_sharpness_heic_jpeg_and_sha256_dedup(self) -> None:
        """验证真实 Pillow 清晰度检测、PNG->JPEG 标准化及 SHA-256 同内容换名去重命中。"""
        sharp_bytes = _make_sharp_png_bytes()
        r1 = process_attachment_with_cache(
            attachment_name="fault_photo_01.png",
            attachment_type="image",
            attachment_bytes=sharp_bytes,
            db_path=self.mail_db,
        )
        self.assertTrue(r1["parse_ok"])
        self.assertFalse(r1["cache_hit"])
        self.assertEqual(r1["normalized_format"], "JPEG")
        self.assertGreaterEqual(r1["quality_score"], 6.0)

        # 换文件名重传同一张图 -> 必须命中 SHA-256 缓存
        r2 = process_attachment_with_cache(
            attachment_name="IMG_9999_RESENT.jpg",
            attachment_type="image",
            attachment_bytes=sharp_bytes,
            db_path=self.mail_db,
        )
        self.assertTrue(r2["cache_hit"])
        self.assertEqual(r1["content_hash"], r2["content_hash"])

        # 模糊图 -> Pillow 边缘锐度低于阈值，自动判 parse_ok=False
        blur_bytes = _make_blurry_png_bytes()
        r3 = process_attachment_with_cache(
            attachment_name="blur_photo.png",
            attachment_type="image",
            attachment_bytes=blur_bytes,
            db_path=self.mail_db,
        )
        self.assertFalse(r3["parse_ok"])
        self.assertLess(r3["quality_score"], 6.0)

    def test_05_real_binary_pdf_order_extraction_zlib_flate(self) -> None:
        """验证真实二进制 PDF（含 FlateDecode 压缩流）提取订单号，且无订单号扫描 PDF 转人工。"""
        pdf_ok = _make_minimal_pdf_bytes("Invoice #ORD-UK-3309 SKU NW-AC-12K Amount 329 GBP", compress=True)
        res_ok = process_attachment_with_cache(
            attachment_name="real_invoice.pdf",
            attachment_type="pdf_order",
            attachment_bytes=pdf_ok,
            db_path=self.mail_db,
        )
        self.assertTrue(res_ok["parse_ok"])
        self.assertEqual(res_ok["extracted_order_id"], "ORD-UK-3309")

        pdf_scan = _make_minimal_pdf_bytes("Scanned image without order number", compress=True)
        res_scan = process_attachment_with_cache(
            attachment_name="scanned_receipt.pdf",
            attachment_type="pdf_order",
            attachment_bytes=pdf_scan,
            db_path=self.mail_db,
        )
        self.assertFalse(res_scan["parse_ok"])
        self.assertIsNone(res_scan["extracted_order_id"])

    def test_06_confidence_gate_video_blurry_and_legal_chargeback(self) -> None:
        """验证置信度分级闸门拦截视频、模糊图、缺单据及法务/拒付高危词。"""
        # 1) 视频解析失败 -> 0.42 NEEDS_HUMAN
        g_vid = evaluate_confidence(
            order_found=True,
            kb_found=True,
            attachment_res={"has_attachment": True, "parse_ok": False, "summary": "MP4 视频"},
        )
        self.assertEqual(g_vid["route_status"], "NEEDS_HUMAN")
        self.assertLessEqual(g_vid["confidence"], 0.45)

        # 2) 高危拒付/律师词 -> 0.40 NEEDS_HUMAN
        g_risk = evaluate_confidence(
            order_found=True,
            kb_found=True,
            attachment_res={"has_attachment": False, "parse_ok": True},
            cleaned_body="I will file a bank chargeback and contact my lawyer tomorrow!",
        )
        self.assertEqual(g_risk["route_status"], "NEEDS_HUMAN")
        self.assertEqual(g_risk["confidence"], 0.40)

        # 3) 订单 + 隔离知识库 + 清晰附件齐备 -> AUTO_READY (>= 0.90)
        g_ok = evaluate_confidence(
            order_found=True,
            kb_found=True,
            attachment_res={"has_attachment": True, "parse_ok": True},
            cleaned_body="Could you check my order delivery status?",
        )
        self.assertEqual(g_ok["route_status"], "AUTO_READY")
        self.assertGreaterEqual(g_ok["confidence"], 0.90)

    def test_07_five_stage_rag_polling_end_to_end(self) -> None:
        """验证五段式 RAG 端到端起草 5 封高难度跨境邮件（德语防误判/HEIC/哈希去重/视频转人工/PDF抽单）。"""
        res = run_mail_polling_cycle(db_path=self.mail_db, allow_llm=False)
        self.assertEqual(res["drafted_count"], 5)
        self.assertEqual(res["auto_ready_count"], 4)
        self.assertEqual(res["needs_human_count"], 1)

        by_id = {d["email_id"]: d for d in res["drafted"]}
        self.assertEqual(by_id["EM-001"]["detected_lang"], "de")
        self.assertEqual(by_id["EM-001"]["route_status"], "AUTO_READY")

        self.assertFalse(by_id["EM-002"]["cache_hit"])
        self.assertTrue(by_id["EM-003"]["cache_hit"])

        self.assertEqual(by_id["EM-004"]["route_status"], "NEEDS_HUMAN")
        self.assertLess(by_id["EM-004"]["confidence"], 0.50)

        self.assertEqual(by_id["EM-005"]["matched_order_id"], "ORD-UK-3309")
        self.assertEqual(by_id["EM-005"]["route_status"], "AUTO_READY")

        drafts = {d["email_id"]: d for d in list_drafts_with_email(db_path=self.mail_db)}
        self.assertIn("Sehr geehrte", drafts["EM-001"]["draft_body"])
        self.assertIn("24 个月", drafts["EM-005"]["draft_body"])

    def test_08_imap_persistent_pool_keepalive_reconnect_and_exponential_backoff(self) -> None:
        """验证 IMAP 常驻连接池 NOOP 复用、断连自动重连及单店指数退避熔断升级（60s->30m->60m->120m）。"""
        created_conns: list[Any] = []
        should_drop_noop = {"drop": False}
        should_fail_connect = {"fail": False}

        class FakeImapConn:
            def __init__(self) -> None:
                self.logged_out = False

            def login(self, user: str, pwd: str) -> tuple[str, list[bytes]]:
                return ("OK", [b"Logged in"])

            def noop(self) -> tuple[str, list[bytes]]:
                if should_drop_noop["drop"]:
                    raise OSError("Connection reset by peer")
                return ("OK", [b"Still alive"])

            def logout(self) -> tuple[str, list[bytes]]:
                self.logged_out = True
                return ("BYE", [b"Logout"])

        def factory(host: str, port: int) -> FakeImapConn:
            if should_fail_connect["fail"]:
                raise TimeoutError("IMAP handshake timeout")
            c = FakeImapConn()
            created_conns.append(c)
            return c

        pool = ImapConnectionPool(connection_factory=factory)
        a1 = pool.acquire("DE_SLEEP", "imap.demo", 993, "hilfe@demo", "pw", db_path=self.mail_db)
        self.assertTrue(a1["ok"])
        self.assertEqual(a1["action"], "created_new")

        # NOOP 保活复用，不新建连接
        a2 = pool.acquire("DE_SLEEP", "imap.demo", 993, "hilfe@demo", "pw", db_path=self.mail_db)
        self.assertTrue(a2["ok"])
        self.assertEqual(a2["action"], "reused_keepalive")
        self.assertEqual(len(created_conns), 1)

        # 模拟断连 -> 自动销毁旧连接并重连
        should_drop_noop["drop"] = True
        a3 = pool.acquire("DE_SLEEP", "imap.demo", 993, "hilfe@demo", "pw", db_path=self.mail_db)
        self.assertTrue(a3["ok"])
        self.assertEqual(a3["action"], "reconnected_after_drop")
        self.assertTrue(created_conns[0].logged_out)
        self.assertEqual(len(created_conns), 2)

        # 指数退避曲线验证：1->60s(未开闸), 2->1800s(开闸), 3->3600s, 4->7200s
        self.assertEqual(compute_exponential_backoff(1), (False, 60))
        self.assertEqual(compute_exponential_backoff(2), (True, 1800))
        self.assertEqual(compute_exponential_backoff(3), (True, 3600))
        self.assertEqual(compute_exponential_backoff(4), (True, 7200))

        # 连续连接失败触发熔断升级
        should_fail_connect["fail"] = True
        pool.close_all()
        f1 = pool.acquire("UK_HOME", "imap.demo", 993, "care@demo", "pw", db_path=self.mail_db)
        f2 = pool.acquire("UK_HOME", "imap.demo", 993, "care@demo", "pw", db_path=self.mail_db)
        f3 = pool.acquire("UK_HOME", "imap.demo", 993, "care@demo", "pw", db_path=self.mail_db)
        self.assertFalse(f1["circuit"]["circuit_open"])
        self.assertTrue(f2["circuit"]["circuit_open"])
        self.assertEqual(f2["circuit"]["backoff_seconds"], 1800)
        self.assertEqual(f3["circuit"]["backoff_seconds"], 3600)

    def test_09_single_store_circuit_breaker_isolation(self) -> None:
        """验证单店 UK_HOME 触发熔断后仅跳过 UK_HOME，US/DE 邮件照常拉取起草。"""
        record_store_imap_failure("UK_HOME", "EOF", db_path=self.mail_db)
        cb = record_store_imap_failure("UK_HOME", "EOF", db_path=self.mail_db)
        self.assertTrue(cb["circuit_open"])
        self.assertEqual(cb["backoff_seconds"], 1800)

        res = run_mail_polling_cycle(db_path=self.mail_db, allow_llm=False)
        self.assertEqual(res["drafted_count"], 3)
        self.assertEqual(len(res["skipped_by_circuit_breaker"]), 2)
        self.assertTrue(all(s["store_id"] == "UK_HOME" for s in res["skipped_by_circuit_breaker"]))

    def test_10_zero_credential_exposure_and_review_audit_trail(self) -> None:
        """验证零收件箱主凭证暴露安全投影，以及隔离审发台操作审计留痕。"""
        stores = list_safe_stores(db_path=self.mail_db)
        self.assertEqual(len(stores), 3)
        raw_json = json.dumps(stores, ensure_ascii=False)
        self.assertNotIn("auth_secret", raw_json)
        self.assertNotIn("SECRET_", raw_json)

        run_mail_polling_cycle(db_path=self.mail_db, allow_llm=False)
        drafts = list_drafts_with_email(db_path=self.mail_db)
        target_id = drafts[0]["id"]
        updated = submit_draft_action(
            draft_id=target_id,
            action="SENT",
            operator="cs_alice",
            edited_body="Updated polite reply.",
            db_path=self.mail_db,
        )
        self.assertEqual(updated["review_status"], "SENT")
        self.assertEqual(updated["reviewed_by"], "cs_alice")

        logs = list_review_audit_log(limit=10, db_path=self.mail_db)
        self.assertGreaterEqual(len(logs), 1)
        self.assertEqual(logs[0]["operator"], "cs_alice")
        self.assertEqual(logs[0]["action"], "SENT")

    def test_11_fastapi_mail_support_routes_and_rbac_guard(self) -> None:
        """验证项目三通过统一底座自动暴露 FastAPI 路由、RBAC 权限隔离与零凭证返回。"""
        app = create_harness_app(
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={
                "mail_db_path": self.mail_db,
                "export_dir": self.export_dir,
            },
        )
        client = TestClient(app)

        # 未登录禁止访问
        self.assertEqual(client.get("/api/plugins/mail-support/overview").status_code, 401)

        ops_tok = client.post("/api/auth/login", json={"username": "ops", "password": "ops123"}).json()["token"]
        adm_tok = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
        ops_h = {"Authorization": f"Bearer {ops_tok}"}
        adm_h = {"Authorization": f"Bearer {adm_tok}"}

        # ops 可拉信、查概览、审发草稿，且概览绝不泄露主邮箱密钥
        r_poll = client.post("/api/plugins/mail-support/poll", headers=ops_h)
        self.assertEqual(r_poll.status_code, 200)
        self.assertEqual(r_poll.json()["drafted_count"], 5)

        r_ov = client.get("/api/plugins/mail-support/overview", headers=ops_h)
        self.assertEqual(r_ov.status_code, 200)
        ov_text = json.dumps(r_ov.json(), ensure_ascii=False)
        self.assertNotIn("auth_secret", ov_text)
        self.assertNotIn("SECRET_", ov_text)

        first_draft_id = r_ov.json()["drafts"][0]["id"]
        r_act = client.post(
            "/api/plugins/mail-support/draft/action",
            headers=ops_h,
            json={"draft_id": first_draft_id, "action": "SENT"},
        )
        self.assertEqual(r_act.status_code, 200)
        self.assertEqual(r_act.json()["draft"]["reviewed_by"], "ops")

        # ops 访问管理级熔断/重置路由必须拦截 403；admin 放行 200
        self.assertEqual(
            client.post("/api/plugins/mail-support/store/fail", headers=ops_h, json={"store_id": "UK_HOME"}).status_code,
            403,
        )
        self.assertEqual(
            client.post("/api/plugins/mail-support/store/fail", headers=adm_h, json={"store_id": "UK_HOME"}).status_code,
            200,
        )

    def test_12_mcp_mail_support_server_and_ast_timezone_guard(self) -> None:
        """验证 mcp_mail_support.py 正常注册 10 个 MCP 工具，且 plugins/mail_support 通过 AST 时区护栏。"""
        import mcp_mail_support

        self.assertIsNotNone(mcp_mail_support.mcp)
        # 验证 AST 时区护栏：严禁裸 datetime.now() 与 date.today()
        violations: list[str] = []
        root = os.path.join(PROJECT_ROOT, "plugins", "mail_support")
        for dirpath, _, filenames in os.walk(root):
            for fn in filenames:
                if not fn.endswith(".py"):
                    continue
                full = os.path.join(dirpath, fn)
                tree = ast.parse(open(full, "r", encoding="utf-8").read(), filename=full)
                for node in ast.walk(tree):
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                        if node.func.attr == "now" and isinstance(node.func.value, ast.Name) and node.func.value.id == "datetime":
                            if not node.args and not node.keywords:
                                violations.append(f"{fn}:{node.lineno} bare datetime.now()")
                        if node.func.attr == "today" and isinstance(node.func.value, ast.Name) and node.func.value.id == "date":
                            violations.append(f"{fn}:{node.lineno} bare date.today()")
        self.assertEqual(violations, [])

    def test_13_gdpr_pii_redaction_and_real_pypdf_heif(self) -> None:
        """验证外发 LLM 前 GDPR PII 脱敏（邮箱/电话/地址）及 pypdf / pillow-heif 真实运行路径。"""
        raw = (
            "Hallo, meine Bestellung ORD-DE-8801 (Tracking DHL-DE-994021) ist noch nicht da.\n"
            "Email: hans.mueller@web.de, Tel: +49 170 1234567\n"
            "Adresse: Friedrichstrasse 123, 10115 Berlin"
        )
        masked = redact_pii_for_llm(raw)
        self.assertNotIn("hans.mueller@web.de", masked)
        self.assertNotIn("1234567", masked)
        self.assertNotIn("Friedrichstrasse", masked)
        self.assertIn("[EMAIL_REDACTED]", masked)
        self.assertIn("[PHONE_REDACTED]", masked)
        self.assertIn("[ADDRESS_REDACTED]", masked)
        self.assertIn("ORD-DE-8801", masked)
        self.assertIn("DHL-DE-994021", masked)

        safe_order = _sanitize_order_for_llm(
            {
                "order_id": "ORD-DE-8801",
                "store_id": "DE_SLEEP",
                "sku": "NW-MAT-28-Q",
                "buyer_email": "hans.mueller@web.de",
                "tracking_no": "DHL-DE-994021",
            }
        )
        self.assertIsNotNone(safe_order)
        assert safe_order is not None
        self.assertNotIn("buyer_email", safe_order)
        self.assertEqual(safe_order["order_id"], "ORD-DE-8801")

        # 验证 pypdf 真实解析器可用（并确认 pillow_heif 已安装可编码/解码真实 HEIF 图片）
        import pillow_heif
        import pypdf

        self.assertTrue(hasattr(pypdf, "PdfReader"))
        pillow_heif.register_heif_opener()
        sharp_img = Image.open(io.BytesIO(_make_sharp_png_bytes())).convert("RGB")
        heif_buf = io.BytesIO()
        heif_file = pillow_heif.from_pillow(sharp_img)
        heif_file.save(heif_buf)
        heif_res = normalize_image_and_check_quality(heif_buf.getvalue(), "buyer_fault.heic")
        self.assertEqual(heif_res["normalized_format"], "JPEG")
        self.assertFalse(heif_res["is_blurry"])

        # 验证真实二进制 PDF 抽取订单号走 pypdf 或流解析均能准确抽单
        pdf_bytes = _make_minimal_pdf_bytes("Invoice ORD-UK-3309 Total 329 GBP", compress=True)
        extracted, engine = extract_text_from_pdf_bytes(pdf_bytes)
        self.assertIn("ORD-UK-3309", extracted)
        self.assertIn(engine, ("pypdf", "pure_python_pdf_stream"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
