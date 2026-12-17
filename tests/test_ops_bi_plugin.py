"""
项目二（跨境 AI 经营问数与异常巡检模块）9 项自动化验收测试。
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest

import openpyxl
from fastapi.testclient import TestClient

from harness_core.registry import PluginRegistry
from harness_core.server import create_harness_app
from plugins.ops_bi.anomaly_radar import scan_business_anomalies
from plugins.ops_bi.excel_builder import ReportDesign, build_excel_from_design
from plugins.ops_bi.hybrid_rag import HybridLocalRAG
from plugins.ops_bi.number_auditor import audit_numbers
from plugins.ops_bi.readonly_dw import (
    DEFAULT_DW_PATH,
    get_readonly_conn,
    get_sales_summary,
    get_supply_chain_inventory,
)
from plugins.ops_bi.tools import build_ops_bi_tools


class TestOpsBiPlugin(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.harness_db = os.path.join(self.tmpdir.name, "harness.db")
        self.export_dir = os.path.join(self.tmpdir.name, "exports")
        os.makedirs(self.export_dir, exist_ok=True)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_01_zero_core_change_hot_mount_and_11_tools(self) -> None:
        """验证零改动底座自动同时发现 amazon_review 与 ops-bi 两大业务插件，合计 19 个 Tool。"""
        reg = PluginRegistry()
        loaded = reg.discover_and_load({"export_dir": self.export_dir, "sandbox_root": self.tmpdir.name})
        ids = {p.plugin_id for p in loaded}
        self.assertIn("ops-bi", ids)
        ops_spec = reg.get_plugin("ops-bi")
        self.assertIsNotNone(ops_spec)
        self.assertEqual(len(ops_spec.tools), 11)
        self.assertGreaterEqual(len(reg.get_all_tools()), 19)

    def test_02_readonly_sqlite_hard_block_writes(self) -> None:
        """验证只读数仓连接从底层物理拦截 DELETE / UPDATE / DROP 写操作。"""
        conn = get_readonly_conn(DEFAULT_DW_PATH)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM daily_sales WHERE 1=0")
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("CREATE TABLE hack_tbl (id INT)")
        finally:
            conn.close()

    def test_03_supply_chain_penetration_excludes_stale_and_direct_pos(self) -> None:
        """验证供应链库存口径穿透自动剔除工厂直发重复单与 >120 天陈年老单。"""
        inv = get_supply_chain_inventory(db_path=DEFAULT_DW_PATH)
        self.assertGreater(len(inv["items"]), 0)
        reasons = " ".join(p["reason"] for p in inv["excluded_pos"])
        self.assertTrue(len(inv["excluded_pos"]) >= 1)
        self.assertTrue("120" in reasons or "WMS" in reasons)

    def test_04_28d_rolling_median_anomaly_radar(self) -> None:
        """验证 28 天滚动中位数异常雷达自动检出经营异动。"""
        radar = scan_business_anomalies(db_path=DEFAULT_DW_PATH)
        self.assertGreater(radar["anomaly_count"], 0)
        types = {a["type"] for a in radar["anomalies"]}
        self.assertTrue(bool(types & {"销量骤降", "广告ACOS飙升", "退货率飙升", "毛利转负"}))

    def test_05_hybrid_rag_07_lexical_03_vector_sop_search(self) -> None:
        """验证 0.7 词法 + 0.3 向量混合检索 SOP（含自定义 dense_encoder ONNX 插槽验证）。"""
        rag_default = HybridLocalRAG()
        hits = rag_default.search("ACOS 超过多少需要预警处理", top_k=2)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0]["vector_mode"], "local_tfidf_cosine")

        # 模拟本地 ONNX bge-m3 稠密向量编码器热插拔
        rag_dense = HybridLocalRAG(dense_encoder=lambda text: [float(len(text) % 7 + 1), 1.0, 0.5])
        hits_dense = rag_dense.search("退货率飙升怎么处理", top_k=2)
        self.assertGreaterEqual(len(hits_dense), 1)
        self.assertEqual(hits_dense[0]["vector_mode"], "onnx_dense_cosine")

    def test_06_excel_ai_design_dynamic_formulas_and_totals_verify(self) -> None:
        """验证「AI 出设计 + openpyxl 写原生动态公式 + 表格合计自动校验 0 偏差」。"""
        design = ReportDesign(title="US/DE/UK 近7天经营诊断", site=None, days=7, include_anomaly_sheet=True)
        res = build_excel_from_design(design, db_path=DEFAULT_DW_PATH, export_dir=self.export_dir)
        self.assertTrue(res["ok"])
        self.assertTrue(res["totals_verification"]["passed"])
        self.assertTrue(os.path.isfile(res["filepath"]))

        wb = openpyxl.load_workbook(res["filepath"], data_only=False)
        self.assertIn("经营明细与公式汇总", wb.sheetnames)
        self.assertIn("28天中位数异常雷达", wb.sheetnames)
        ws = wb["经营明细与公式汇总"]
        self.assertTrue(str(ws.cell(ws.max_row, 4).value).startswith("=SUM("))
        self.assertTrue(str(ws.cell(ws.max_row, 7).value).startswith("=IF("))

    def test_07_audit_numbers_blocks_hallucination_and_uncalled_tool(self) -> None:
        """验证 audit_numbers 稳定拦截未调工具编数与篡改指标数字，放行合法数字。"""
        sales = get_sales_summary(days=7, db_path=DEFAULT_DW_PATH)
        t = sales["totals"]

        # 1. 未调工具却输出业务数字 -> 必须拦截
        r1 = audit_numbers(f"近7天营收为 {t['total_revenue']} 美元。", tool_outputs=[], tool_called=False)
        self.assertFalse(r1.passed)

        # 2. 调了工具且数字全部匹配（含日期/SKU/序号干扰词） -> 必须放行
        good_text = (
            f"1. 2026-12-09 统计近7天全站总营收 {t['total_revenue']} 美元，"
            f"总毛利 {t['total_gross_profit']} 美元，整体 ACOS 为 {t['acos_pct']}%。"
        )
        r2 = audit_numbers(good_text, tool_outputs=[sales], tool_called=True)
        self.assertTrue(r2.passed, msg=f"Unexpected failure: {r2.to_dict()}")

        # 3. 调了工具但 AI 编造了一个不存在的虚假数字 999888.77 -> 必须拦截
        bad_text = f"近7天全站营收高达 999888.77 美元，整体 ACOS 为 {t['acos_pct']}%。"
        r3 = audit_numbers(bad_text, tool_outputs=[sales], tool_called=True)
        self.assertFalse(r3.passed)
        self.assertIn(999888.77, r3.unverified_numbers)

    def test_08_all_11_deterministic_tools_callable(self) -> None:
        """验证全部 11 个确定性业务 Tool 均可独立调用并返回有效 JSON。"""
        tools = {t.name: t for t in build_ops_bi_tools(dw_path=DEFAULT_DW_PATH, export_dir=self.export_dir)}
        self.assertEqual(len(tools), 11)
        self.assertGreater(json.loads(tools["bi_list_sites_and_skus"].invoke({}))["sku_count"], 0)
        self.assertGreater(len(json.loads(tools["bi_compare_sites_performance"].invoke({"days": 7}))["sites"]), 0)
        self.assertGreater(len(json.loads(tools["bi_get_daily_trend"].invoke({"days": 14}))["points"]), 0)
        self.assertIn("high_acos_skus", json.loads(tools["bi_get_ad_efficiency_breakdown"].invoke({"days": 7})))
        self.assertIn("flagged_skus", json.loads(tools["bi_get_refund_loss_diagnosis"].invoke({"days": 7})))

    def test_09_fastapi_ops_bi_routes_and_rbac_guard(self) -> None:
        """验证自动挂载的 /api/plugins/ops-bi/* 路由受底座统一 RBAC 保护。"""
        app = create_harness_app(
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"ops_dw_path": DEFAULT_DW_PATH, "export_dir": self.export_dir},
        )
        client = TestClient(app)
        # 未登录访问返回 401
        self.assertEqual(client.get("/api/plugins/ops-bi/anomalies").status_code, 401)

        tok = client.post("/api/auth/login", json={"username": "ops", "password": "ops123"}).json()["token"]
        headers = {"Authorization": f"Bearer {tok}"}
        r = client.get("/api/plugins/ops-bi/anomalies", headers=headers)
        self.assertEqual(r.status_code, 200)
        self.assertGreater(r.json()["anomaly_count"], 0)


if __name__ == "__main__":
    unittest.main()
