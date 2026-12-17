"""
跨境 AI 经营问数与异常巡检插件注册入口（零改动 Harness 底座自动挂载）。
"""

from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, Depends

from harness_core.registry import PROJECT_ROOT, PluginSpec, SkillMetadata
from plugins.ops_bi.anomaly_radar import scan_business_anomalies
from plugins.ops_bi.excel_builder import build_excel_from_design, plan_report_design_with_ai
from plugins.ops_bi.hybrid_rag import DEFAULT_SOP_PATH, HybridLocalRAG
from plugins.ops_bi.readonly_dw import DEFAULT_DW_PATH, compare_sites_performance, get_sales_summary, get_supply_chain_inventory
from plugins.ops_bi.tools import build_ops_bi_tools


def _make_bi_fallback(dw_path: str):
    def _fallback(message: str) -> dict[str, Any] | None:
        if not any(k in message for k in ("经营", "数仓", "异常", "雷达", "ACOS", "acos", "毛利", "库存", "站点", "退货", "报表")):
            return None
        radar = scan_business_anomalies(db_path=dw_path)
        sales = get_sales_summary(days=7, db_path=dw_path)
        t = sales.get("totals", {})
        return {
            "reply": (
                f"【离线确定性 BI 模式】近 7 天全站总营收 `${t.get('total_revenue', 0)}`，"
                f"总毛利 `${t.get('total_gross_profit', 0)}`（毛利率 `{t.get('gross_margin_pct', 0)}%`），"
                f"整体 ACOS `{t.get('acos_pct', 0)}%`；28 天滚动中位数雷达共检出 **{radar.get('anomaly_count', 0)}** 条经营异动。"
            ),
            "tool_trace": [
                {"tool": "bi_get_sales_summary", "args": {"days": 7}, "result_summary": f"总营收 {t.get('total_revenue')}"},
                {"tool": "bi_scan_business_anomalies", "args": {}, "result_summary": f"异常 {radar.get('anomaly_count')} 条"},
            ],
        }

    return _fallback


def register_plugin(context: dict[str, Any], skill_meta: SkillMetadata) -> PluginSpec:
    sandbox_root = context.get("sandbox_root", PROJECT_ROOT)
    dw_path = context.get("ops_dw_path", DEFAULT_DW_PATH)
    sop_path = context.get("ops_sop_path", DEFAULT_SOP_PATH)
    export_dir = context.get("export_dir", os.path.join(sandbox_root, "exports"))
    get_current_user = context.get("get_current_user")

    tools = build_ops_bi_tools(dw_path=dw_path, sop_path=sop_path, export_dir=export_dir)
    rag = HybridLocalRAG(doc_path=sop_path)

    router = APIRouter(prefix="/api/plugins/ops-bi", tags=["plugin:ops-bi"])
    deps = [Depends(get_current_user)] if callable(get_current_user) else []

    @router.get("/summary", dependencies=deps)
    def api_summary(site: str | None = None, days: int = 7):
        return get_sales_summary(site=site, days=days, db_path=dw_path)

    @router.get("/sites-compare", dependencies=deps)
    def api_sites_compare(days: int = 7):
        return compare_sites_performance(days=days, db_path=dw_path)

    @router.get("/inventory", dependencies=deps)
    def api_inventory(site: str | None = None, sku: str | None = None):
        return get_supply_chain_inventory(site=site, sku=sku, db_path=dw_path)

    @router.get("/anomalies", dependencies=deps)
    def api_anomalies(site: str | None = None):
        return scan_business_anomalies(site=site, db_path=dw_path)

    @router.get("/sop-search", dependencies=deps)
    def api_sop_search(q: str, top_k: int = 3):
        return {"query": q, "hits": rag.search(query=q, top_k=top_k)}

    @router.post("/export-excel", dependencies=deps)
    def api_export_excel(requirement: str = "导出全站近7天经营诊断报表"):
        design, mode = plan_report_design_with_ai(requirement, allow_llm=False)
        res = build_excel_from_design(design, db_path=dw_path, export_dir=export_dir)
        res["design_mode"] = mode
        return res

    return PluginSpec(
        plugin_id=skill_meta.skill_id,
        name=skill_meta.name,
        description=skill_meta.description,
        skill=skill_meta,
        tools=tools,
        router=router,
        fallback_handler=_make_bi_fallback(dw_path),
        status="active",
    )
