"""
工作台与 Harness 底座 13 项自动化验收测试。
"""

from __future__ import annotations

import ast
import json
import os
import tempfile
import unittest

import openpyxl
from fastapi.testclient import TestClient

from harness_core.registry import PROJECT_ROOT, PluginRegistry
from harness_core.server import create_harness_app
from plugins.amazon_review.analyzer import compute_stratified_insights, run_incremental_extraction
from plugins.amazon_review.db import DEFAULT_DB_PATH, ingest_reviews_batch
from plugins.amazon_review.rate_limit_scheduler import report_rate_limit
from plugins.amazon_review.tools import build_amazon_review_tools
from plugins.amazon_review.translator import detect_language, run_incremental_translation


class TestHarnessAndWorkbench(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.harness_db = os.path.join(self.tmpdir.name, "harness.db")
        self.amazon_db = os.path.join(self.tmpdir.name, "amazon.db")
        self.export_dir = os.path.join(self.tmpdir.name, "exports")
        os.makedirs(self.export_dir, exist_ok=True)

        # 预置一份标准测试商品
        ingest_reviews_batch(
            asin="B0TEST0001",
            site="DE",
            title="Test Solar Lights 20m",
            total_ratings=1000,
            star_distribution={"5": 70, "4": 15, "3": 5, "2": 5, "1": 5},
            reviews=[
                {
                    "review_id": "RTEST00001",
                    "stars": 5,
                    "title": "Sehr hell",
                    "body": "Das Licht ist sehr hell und wasserdicht im Garten.",
                    "variant": "Warm White",
                    "verified_purchase": 1,
                    "helpful_votes": 12,
                },
                {
                    "review_id": "RTEST00002",
                    "stars": 1,
                    "title": "Defekt nach 2 Tagen",
                    "body": "Akku hält nicht und ist nach dem Regen kaputt gegangen.",
                    "variant": "Cool White",
                    "verified_purchase": 1,
                    "helpful_votes": 8,
                },
            ],
            db_path=self.amazon_db,
        )
        run_incremental_extraction("B0TEST0001", schema_name="tools_garden", force_reextract=False, db_path=self.amazon_db)

        self.app = create_harness_app(
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"amazon_db_path": self.amazon_db, "export_dir": self.export_dir},
        )
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _login_headers(self, username: str, password: str) -> dict[str, str]:
        r = self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(r.status_code, 200)
        return {"Authorization": f"Bearer {r.json()['token']}"}

    def test_01_plugin_auto_discovery_and_skill_md_parsing(self) -> None:
        reg = PluginRegistry()
        loaded = reg.discover_and_load({"amazon_db_path": self.amazon_db, "sandbox_root": self.tmpdir.name})
        ids = [p.plugin_id for p in loaded]
        self.assertIn("amazon_review", ids)
        self.assertGreaterEqual(len(reg.get_all_tools()), 7)

    def test_02_rbac_pbkdf2_and_admin_403_isolation(self) -> None:
        ops_h = self._login_headers("ops", "ops123")
        adm_h = self._login_headers("admin", "admin123")

        # ops 访问管理接口严格拦 403
        r_ops_users = self.client.get("/api/admin/users", headers=ops_h)
        self.assertEqual(r_ops_users.status_code, 403)

        # admin 正常访问，且绝不泄露 password_hash / password_salt
        r_adm_users = self.client.get("/api/admin/users", headers=adm_h)
        self.assertEqual(r_adm_users.status_code, 200)
        raw_text = json.dumps(r_adm_users.json())
        self.assertNotIn("password_hash", raw_text)
        self.assertNotIn("password_salt", raw_text)

    def test_03_harness_config_persistence_and_admin_guard(self) -> None:
        ops_h = self._login_headers("ops", "ops123")
        adm_h = self._login_headers("admin", "admin123")

        r_forbid = self.client.put(
            "/api/harness/config",
            headers=ops_h,
            json={"model": "local-rule", "reasoning_effort": "high", "speed_mode": "safe"},
        )
        self.assertEqual(r_forbid.status_code, 403)

        r_ok = self.client.put(
            "/api/harness/config",
            headers=adm_h,
            json={"model": "local-rule", "reasoning_effort": "high", "speed_mode": "safe"},
        )
        self.assertEqual(r_ok.status_code, 200)
        cfg = self.client.get("/api/harness/config", headers=ops_h).json()
        self.assertEqual(cfg["model"], "local-rule")
        self.assertEqual(cfg["reasoning_effort"], "high")
        self.assertEqual(cfg["batch_size"], 3)

    def test_04_sandbox_path_traversal_guard(self) -> None:
        adm_h = self._login_headers("admin", "admin123")
        for bad_name in ("../.env", "..\\secrets.txt", "/etc/passwd", "C:\\Windows\\win.ini"):
            r = self.client.get("/api/files/preview", params={"root": "workspace", "filename": bad_name}, headers=adm_h)
            self.assertEqual(r.status_code, 400)

        w = self.client.post(
            "/api/files/write",
            headers=adm_h,
            json={"root": "workspace", "filename": "note.md", "content": "hello sandbox"},
        )
        self.assertEqual(w.status_code, 200)
        p = self.client.get("/api/files/preview", params={"root": "workspace", "filename": "note.md"}, headers=adm_h)
        self.assertEqual(p.status_code, 200)
        self.assertIn("hello sandbox", p.json()["content"])

    def test_05_real_db_stratified_weighting_math(self) -> None:
        # 使用真实 836 条德国站数据验证分层加权纠偏
        self.assertTrue(os.path.exists(DEFAULT_DB_PATH))
        ins = compute_stratified_insights("B0GDFC6T4M", db_path=DEFAULT_DB_PATH)
        self.assertTrue(ins["exists"])
        self.assertEqual(ins["total_analyzed"], 493)
        self.assertGreater(ins["avg_stars_corrected"], 0)
        self.assertLessEqual(ins["avg_stars_corrected"], 5.0)

    def test_06_idempotent_ingest_and_double_cache_zero_cost(self) -> None:
        res2 = run_incremental_extraction("B0TEST0001", schema_name="tools_garden", force_reextract=False, db_path=self.amazon_db)
        self.assertEqual(res2["newly_extracted"], 0)
        self.assertEqual(res2["cache_hits"], 2)

    def test_07_language_detection_and_translation_cache(self) -> None:
        self.assertEqual(detect_language("Das Licht ist sehr hell und wasserdicht im Garten."), "de")
        self.assertEqual(detect_language("The battery stops working after two days."), "en")
        tr1 = run_incremental_translation("B0TEST0001", force_retranslate=False, db_path=self.amazon_db)
        self.assertEqual(tr1["newly_translated"], 2)
        tr2 = run_incremental_translation("B0TEST0001", force_retranslate=False, db_path=self.amazon_db)
        self.assertEqual(tr2["newly_translated"], 0)
        self.assertEqual(tr2["cache_hits"], 2)

    def test_08_export_excel_html_markdown_triple_bundle(self) -> None:
        tools = {t.name: t for t in build_amazon_review_tools(db_path=self.amazon_db, export_dir=self.export_dir, sandbox_root=self.tmpdir.name)}
        res = json.loads(tools["export_amazon_report"].invoke({"asin": "B0TEST0001"}))
        self.assertTrue(res["ok"])
        xlsx_path = os.path.join(self.export_dir, res["excel_filename"])
        html_path = os.path.join(self.export_dir, res["html_filename"])
        md_path = os.path.join(self.export_dir, res["markdown_filename"])
        self.assertTrue(os.path.exists(xlsx_path))
        self.assertTrue(os.path.exists(html_path))
        self.assertTrue(os.path.exists(md_path))
        wb = openpyxl.load_workbook(xlsx_path)
        self.assertGreaterEqual(len(wb.sheetnames), 4)

    def test_09_rate_limit_profile_rotation_and_cooldown(self) -> None:
        r1 = report_rate_limit("profile_a", reason="HTTP 429", db_path=self.amazon_db)
        self.assertEqual(r1["cooldown_sec"], 180)
        self.assertTrue(r1["next_profile"])
        r2 = report_rate_limit("profile_a", reason="HTTP 429 again", db_path=self.amazon_db)
        self.assertEqual(r2["cooldown_sec"], 360)

    def test_10_chrome_extension_mv3_integrity(self) -> None:
        manifest_path = os.path.join(PROJECT_ROOT, "chrome_extension", "manifest.json")
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["manifest_version"], 3)
        ext_js = (
            open(os.path.join(PROJECT_ROOT, "chrome_extension", "content.js"), "r", encoding="utf-8").read()
            + "\n"
            + open(os.path.join(PROJECT_ROOT, "chrome_extension", "background.js"), "r", encoding="utf-8").read()
        )
        self.assertIn("arp-review", ext_js)

    def test_11_user_chat_history_physical_isolation(self) -> None:
        adm_h = self._login_headers("admin", "admin123")
        ops_h = self._login_headers("ops", "ops123")
        # 切换为 local-rule 验证确定性路径并检查会话隔离
        self.client.put(
            "/api/harness/config",
            headers=adm_h,
            json={"model": "local-rule", "reasoning_effort": "medium", "speed_mode": "balanced"},
        )
        self.client.post("/api/agent/chat", headers=adm_h, json={"message": "分析 B0TEST0001"})
        adm_hist = self.client.get("/api/agent/history", headers=adm_h).json()["messages"]
        ops_hist = self.client.get("/api/agent/history", headers=ops_h).json()["messages"]
        self.assertEqual(len(adm_hist), 2)
        self.assertEqual(len(ops_hist), 0)

    def test_12_ast_timezone_guard(self) -> None:
        """AST 静态扫描：严禁后端出现裸 datetime.now() 或 date.today()。"""
        violations: list[str] = []
        for folder in ("harness_core", "plugins"):
            root = os.path.join(PROJECT_ROOT, folder)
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

    def test_13_zero_secret_leak_in_api_and_templates(self) -> None:
        health = self.client.get("/api/health").json()
        self.assertEqual(health["status"], "ok")
        env_ex = open(os.path.join(PROJECT_ROOT, ".env.example"), "r", encoding="utf-8").read()
        self.assertNotIn("sk-", env_ex)

    def test_14_chrome_deep_crawl_task_queue_lifecycle(self) -> None:
        """验证 Harness/MCP 下发深度采集任务 -> Chrome MV3 认领 -> 进度上报 -> 自动完成闭环。"""
        tools = {t.name: t for t in build_amazon_review_tools(db_path=self.amazon_db, export_dir=self.export_dir, sandbox_root=self.tmpdir.name)}
        self.assertIn("dispatch_chrome_deep_crawl", tools)
        self.assertIn("check_crawl_task_status", tools)

        # 1. 通过 Agent Tool 下发任务（第二次重复下发应幂等复用）
        dispatched = json.loads(tools["dispatch_chrome_deep_crawl"].invoke({"url_or_asin": "https://www.amazon.de/dp/B0GDFC6T4M", "keywords": "licht, akku"}))
        self.assertTrue(dispatched["ok"])
        tid = dispatched["task"]["task_id"]
        self.assertEqual(dispatched["task"]["asin"], "B0GDFC6T4M")
        self.assertEqual(dispatched["task"]["status"], "pending")
        self.assertFalse(dispatched["task"]["reused_existing"])

        dispatched2 = json.loads(tools["dispatch_chrome_deep_crawl"].invoke({"url_or_asin": "B0GDFC6T4M", "site": "DE"}))
        self.assertTrue(dispatched2["task"]["reused_existing"])
        self.assertEqual(dispatched2["task"]["task_id"], tid)

        # 2. Chrome 扩展通过 /api/crawl-tasks/next 原子认领
        claimed = self.client.get("/api/crawl-tasks/next").json()
        self.assertTrue(claimed["ok"])
        self.assertEqual(claimed["task"]["task_id"], tid)
        self.assertEqual(claimed["task"]["status"], "running")

        # 再次拉取应返回 None（队列已空）
        empty = self.client.get("/api/crawl-tasks/next").json()
        self.assertIsNone(empty["task"])

        # 3. Chrome 扩展上报进度与完成
        prog = self.client.post(
            f"/api/crawl-tasks/{tid}/progress",
            json={"collected_count": 128, "slice_index": 5, "total_slices": 24, "status_text": "采集中"},
        )
        self.assertEqual(prog.status_code, 200)
        self.assertEqual(prog.json()["task"]["collected_count"], 128)

        done = self.client.post(
            f"/api/crawl-tasks/{tid}/complete",
            json={"status": "completed", "collected_count": 320, "slice_index": 24, "total_slices": 24, "status_text": "完成"},
        )
        self.assertEqual(done.status_code, 200)

        # 4. Agent Tool 查询最终任务状态
        status = json.loads(tools["check_crawl_task_status"].invoke({"task_id": tid}))
        self.assertTrue(status["ok"])
        self.assertEqual(status["task"]["status"], "completed")
        self.assertEqual(status["task"]["collected_count"], 320)


if __name__ == "__main__":
    unittest.main()
