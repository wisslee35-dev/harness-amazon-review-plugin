"""
项目二（ops-bi）11 项确定性 Text-to-Tool 业务查询与自动化生表工具集。
"""

from __future__ import annotations

import json
from typing import Any, Optional

from langchain_core.tools import tool

from plugins.ops_bi.anomaly_radar import scan_business_anomalies
from plugins.ops_bi.excel_builder import DEFAULT_EXPORT_DIR, build_excel_from_design, plan_report_design_with_ai
from plugins.ops_bi.hybrid_rag import DEFAULT_SOP_PATH, HybridLocalRAG
from plugins.ops_bi.readonly_dw import (
    DEFAULT_DW_PATH,
    compare_sites_performance,
    get_ad_efficiency_breakdown,
    get_daily_trend,
    get_refund_loss_diagnosis,
    get_sales_summary,
    get_sku_ranking,
    get_supply_chain_inventory,
    list_sites_and_skus,
)


def build_ops_bi_tools(
    dw_path: str = DEFAULT_DW_PATH,
    sop_path: str = DEFAULT_SOP_PATH,
    export_dir: str = DEFAULT_EXPORT_DIR,
) -> list[Any]:
    rag = HybridLocalRAG(doc_path=sop_path)

    @tool
    def bi_list_sites_and_skus() -> str:
        """查询只读经营数仓覆盖的所有站点（US/DE/UK）、数据日期范围与 SKU 商品目录。"""
        return json.dumps(list_sites_and_skus(db_path=dw_path), ensure_ascii=False)

    @tool
    def bi_get_sales_summary(site: Optional[str] = None, sku: Optional[str] = None, days: int = 7) -> str:
        """查询近 N 天（1-90）指定站点或 SKU 的销量、营收、广告费、ACOS、退货率与毛利确定性汇总。"""
        return json.dumps(get_sales_summary(site=site, sku=sku, days=days, db_path=dw_path), ensure_ascii=False)

    @tool
    def bi_get_sku_ranking(
        metric: str = "revenue", days: int = 7, site: Optional[str] = None, top_n: int = 5
    ) -> str:
        """按营收(revenue)/毛利(gross_profit)/销量(units_sold)/ACOS(acos_pct)输出近 N 天 SKU 排行榜。"""
        return json.dumps(
            get_sku_ranking(metric=metric, days=days, site=site, top_n=top_n, db_path=dw_path),
            ensure_ascii=False,
        )

    @tool
    def bi_get_daily_trend(site: Optional[str] = None, sku: Optional[str] = None, days: int = 14) -> str:
        """查询近 N 天按日经营趋势序列（销量、营收、广告费、ACOS、毛利、毛利率），用于趋势归因分析。"""
        return json.dumps(get_daily_trend(site=site, sku=sku, days=days, db_path=dw_path), ensure_ascii=False)

    @tool
    def bi_compare_sites_performance(days: int = 7) -> str:
        """横向对比各站点（US/DE/UK）近 N 天的营收占比、毛利率、ACOS 与退货率表现。"""
        return json.dumps(compare_sites_performance(days=days, db_path=dw_path), ensure_ascii=False)

    @tool
    def bi_get_ad_efficiency_breakdown(
        acos_threshold: float = 25.0, days: int = 7, site: Optional[str] = None
    ) -> str:
        """广告投放效率诊断：筛选 ACOS 高于阈值的烧钱 SKU 并输出全站整体 ACOS 指标。"""
        return json.dumps(
            get_ad_efficiency_breakdown(acos_threshold=acos_threshold, days=days, site=site, db_path=dw_path),
            ensure_ascii=False,
        )

    @tool
    def bi_get_refund_loss_diagnosis(
        refund_threshold: float = 10.0, days: int = 7, site: Optional[str] = None
    ) -> str:
        """退货与亏损专项诊断：定位退货率高于阈值或毛利为负的异常 SKU。"""
        return json.dumps(
            get_refund_loss_diagnosis(refund_threshold=refund_threshold, days=days, site=site, db_path=dw_path),
            ensure_ascii=False,
        )

    @tool
    def bi_get_supply_chain_inventory(site: Optional[str] = None, sku: Optional[str] = None) -> str:
        """供应链库存口径穿透查询（现货/真实在途/生产中/计划中），自动剔除工厂直发重复单与超 120 天陈年老单。"""
        return json.dumps(get_supply_chain_inventory(site=site, sku=sku, db_path=dw_path), ensure_ascii=False)

    @tool
    def bi_scan_business_anomalies(
        site: Optional[str] = None, recent_days: int = 2, baseline_days: int = 28
    ) -> str:
        """运行 28 天滚动中位数异常雷达，自动扫描销量骤降、ACOS 飙升、退货率飙升、毛利转负 4 类异动。"""
        return json.dumps(
            scan_business_anomalies(site=site, recent_days=recent_days, baseline_days=baseline_days, db_path=dw_path),
            ensure_ascii=False,
        )

    @tool
    def bi_search_ops_sop(query: str, top_k: int = 3) -> str:
        """基于 0.7 BM25 词法 + 0.3 向量本地混合检索公司运营 SOP 与制度库（零嵌入 API 费）。"""
        return json.dumps({"query": query, "hits": rag.search(query=query, top_k=top_k)}, ensure_ascii=False)

    @tool
    def bi_generate_excel_report(requirement: str) -> str:
        """按「AI 出 JSON 设计蓝图 + openpyxl 确定性写原生动态公式」生成带条件标红与合计校验的 Excel 经营诊断报表。"""
        design, mode = plan_report_design_with_ai(requirement, allow_llm=True)
        res = build_excel_from_design(design, db_path=dw_path, export_dir=export_dir)
        res["design_mode"] = mode
        return json.dumps(res, ensure_ascii=False)

    return [
        bi_list_sites_and_skus,
        bi_get_sales_summary,
        bi_get_sku_ranking,
        bi_get_daily_trend,
        bi_compare_sites_performance,
        bi_get_ad_efficiency_breakdown,
        bi_get_refund_loss_diagnosis,
        bi_get_supply_chain_inventory,
        bi_scan_business_anomalies,
        bi_search_ops_sop,
        bi_generate_excel_report,
    ]
