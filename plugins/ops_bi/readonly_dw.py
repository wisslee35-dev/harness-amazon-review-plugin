"""
只读 SQLite 经营数仓底座与确定性业务查询集（Text-to-Tool 防幻觉核心）。

安全与确定性保障：
1. 双重只读锁：SQLite URI `mode=ro` + `PRAGMA query_only = ON`，物理杜绝越权写库/删表；
2. 零任意直写 SQL：全部多表关联、汇总、比率、供应链穿透口径均固化为确定性 Python/SQL 模板；
3. 严守 AST 时区护栏：统一使用 datetime.now(timezone.utc).date()，禁用裸 date.today()。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_DW_PATH = os.path.join(PROJECT_ROOT, "data", "ecommerce_dw.db")
STALE_PO_DAYS = 120


def get_readonly_conn(db_path: str = DEFAULT_DW_PATH) -> sqlite3.Connection:
    """强制只读连接（URI mode=ro + PRAGMA query_only=ON），严防越权写库。"""
    norm_path = os.path.abspath(db_path).replace("\\", "/")
    uri = f"file:{norm_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON;")
    return conn


def list_sites_and_skus(db_path: str = DEFAULT_DW_PATH) -> dict[str, Any]:
    """查询数仓覆盖的所有站点、日期范围与 SKU 基础目录。"""
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        sites = [r["site"] for r in cur.execute("SELECT DISTINCT site FROM daily_sales ORDER BY site").fetchall()]
        dr = cur.execute("SELECT MIN(biz_date) AS min_d, MAX(biz_date) AS max_d FROM daily_sales").fetchone()
        prods = [dict(r) for r in cur.execute("SELECT sku, name, category FROM products ORDER BY sku").fetchall()]
        return {
            "sites": sites,
            "date_range": f"{dr['min_d']} ~ {dr['max_d']}" if dr and dr["min_d"] else "",
            "sku_count": len(prods),
            "products": prods,
        }
    finally:
        conn.close()


def get_sales_summary(
    site: Optional[str] = None,
    sku: Optional[str] = None,
    days: int = 7,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """查询近 N 天销售、营收、广告费、ACOS、退货率与毛利汇总（含确定性总计）。"""
    days = max(1, min(int(days), 90))
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        max_date_row = cur.execute("SELECT MAX(biz_date) AS max_d FROM daily_sales").fetchone()
        if not max_date_row or not max_date_row["max_d"]:
            return {"error": "数仓暂无销售数据"}

        end_date = date.fromisoformat(max_date_row["max_d"])
        start_date = end_date - timedelta(days=days - 1)

        where_clauses = ["ds.biz_date BETWEEN ? AND ?"]
        params: list[Any] = [start_date.isoformat(), end_date.isoformat()]
        if site:
            where_clauses.append("UPPER(ds.site) = UPPER(?)")
            params.append(site.strip())
        if sku:
            where_clauses.append("UPPER(ds.sku) = UPPER(?)")
            params.append(sku.strip())

        sql = f"""
        SELECT
            ds.site,
            ds.sku,
            p.name AS product_name,
            SUM(ds.units_sold) AS total_units,
            ROUND(SUM(ds.revenue), 2) AS total_revenue,
            ROUND(SUM(ds.ad_spend), 2) AS total_ad_spend,
            SUM(ds.refund_units) AS total_refunds,
            ROUND(SUM(ds.gross_profit), 2) AS total_gross_profit
        FROM daily_sales ds
        JOIN products p ON ds.sku = p.sku
        WHERE {' AND '.join(where_clauses)}
        GROUP BY ds.site, ds.sku, p.name
        ORDER BY total_revenue DESC
        """
        rows = [dict(r) for r in cur.execute(sql, params).fetchall()]

        for r in rows:
            rev = r["total_revenue"] or 0.0
            units = r["total_units"] or 0
            r["acos_pct"] = round((r["total_ad_spend"] / rev) * 100, 2) if rev > 0 else 0.0
            r["gross_margin_pct"] = round((r["total_gross_profit"] / rev) * 100, 2) if rev > 0 else 0.0
            r["refund_rate_pct"] = round((r["total_refunds"] / units) * 100, 2) if units > 0 else 0.0

        sum_units = sum(r["total_units"] for r in rows)
        sum_rev = round(sum(r["total_revenue"] for r in rows), 2)
        sum_ad = round(sum(r["total_ad_spend"] for r in rows), 2)
        sum_refund = sum(r["total_refunds"] for r in rows)
        sum_profit = round(sum(r["total_gross_profit"] for r in rows), 2)

        return {
            "date_range": f"{start_date.isoformat()} ~ {end_date.isoformat()}",
            "days": days,
            "filter": {"site": site, "sku": sku},
            "totals": {
                "total_units": sum_units,
                "total_revenue": sum_rev,
                "total_ad_spend": sum_ad,
                "total_refunds": sum_refund,
                "total_gross_profit": sum_profit,
                "acos_pct": round((sum_ad / sum_rev) * 100, 2) if sum_rev > 0 else 0.0,
                "gross_margin_pct": round((sum_profit / sum_rev) * 100, 2) if sum_rev > 0 else 0.0,
                "refund_rate_pct": round((sum_refund / sum_units) * 100, 2) if sum_units > 0 else 0.0,
            },
            "items": rows,
        }
    finally:
        conn.close()


def get_sku_ranking(
    metric: str = "revenue",
    days: int = 7,
    site: Optional[str] = None,
    top_n: int = 5,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """按指定指标（revenue / gross_profit / units_sold / acos_pct）输出近 N 天 SKU 排行榜。"""
    metric_map = {
        "revenue": "total_revenue",
        "gross_profit": "total_gross_profit",
        "units_sold": "total_units",
        "acos_pct": "acos_pct",
    }
    sort_col = metric_map.get(metric, "total_revenue")
    summary = get_sales_summary(site=site, sku=None, days=days, db_path=db_path)
    if "error" in summary:
        return summary
    ranked = sorted(summary["items"], key=lambda x: x[sort_col], reverse=True)[: max(1, min(int(top_n), 20))]
    return {
        "date_range": summary["date_range"],
        "metric": metric,
        "site": site or "ALL",
        "top_n": len(ranked),
        "ranking": ranked,
    }


def get_daily_trend(
    site: Optional[str] = None,
    sku: Optional[str] = None,
    days: int = 14,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """查询近 N 天按日经营趋势（销量/营收/广告/毛利/ACOS），用于趋势归因与图表渲染。"""
    days = max(1, min(int(days), 90))
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        max_row = cur.execute("SELECT MAX(biz_date) AS max_d FROM daily_sales").fetchone()
        if not max_row or not max_row["max_d"]:
            return {"error": "数仓暂无数据"}
        end_date = date.fromisoformat(max_row["max_d"])
        start_date = end_date - timedelta(days=days - 1)

        where = ["biz_date BETWEEN ? AND ?"]
        params: list[Any] = [start_date.isoformat(), end_date.isoformat()]
        if site:
            where.append("UPPER(site) = UPPER(?)")
            params.append(site.strip())
        if sku:
            where.append("UPPER(sku) = UPPER(?)")
            params.append(sku.strip())

        rows = [
            dict(r)
            for r in cur.execute(
                f"""
                SELECT biz_date,
                       SUM(units_sold) AS units_sold,
                       ROUND(SUM(revenue), 2) AS revenue,
                       ROUND(SUM(ad_spend), 2) AS ad_spend,
                       SUM(refund_units) AS refund_units,
                       ROUND(SUM(gross_profit), 2) AS gross_profit
                FROM daily_sales
                WHERE {' AND '.join(where)}
                GROUP BY biz_date
                ORDER BY biz_date ASC
                """,
                params,
            ).fetchall()
        ]
        for r in rows:
            r["acos_pct"] = round(r["ad_spend"] / r["revenue"] * 100, 2) if r["revenue"] > 0 else 0.0
            r["gross_margin_pct"] = round(r["gross_profit"] / r["revenue"] * 100, 2) if r["revenue"] > 0 else 0.0
        return {
            "date_range": f"{start_date.isoformat()} ~ {end_date.isoformat()}",
            "filter": {"site": site, "sku": sku},
            "points": rows,
        }
    finally:
        conn.close()


def compare_sites_performance(days: int = 7, db_path: str = DEFAULT_DW_PATH) -> dict[str, Any]:
    """多站点（US/DE/UK）横向经营对比：营收占比、毛利率、ACOS、退货率。"""
    days = max(1, min(int(days), 90))
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        max_row = cur.execute("SELECT MAX(biz_date) AS max_d FROM daily_sales").fetchone()
        if not max_row or not max_row["max_d"]:
            return {"error": "数仓暂无数据"}
        end_date = date.fromisoformat(max_row["max_d"])
        start_date = end_date - timedelta(days=days - 1)

        rows = [
            dict(r)
            for r in cur.execute(
                """
                SELECT site,
                       SUM(units_sold) AS total_units,
                       ROUND(SUM(revenue), 2) AS total_revenue,
                       ROUND(SUM(ad_spend), 2) AS total_ad_spend,
                       SUM(refund_units) AS total_refunds,
                       ROUND(SUM(gross_profit), 2) AS total_gross_profit
                FROM daily_sales
                WHERE biz_date BETWEEN ? AND ?
                GROUP BY site
                ORDER BY total_revenue DESC
                """,
                (start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        ]
        grand_rev = sum(r["total_revenue"] for r in rows) or 1.0
        for r in rows:
            rev = r["total_revenue"] or 0.0
            units = r["total_units"] or 0
            r["revenue_share_pct"] = round(rev / grand_rev * 100, 2)
            r["acos_pct"] = round(r["total_ad_spend"] / rev * 100, 2) if rev > 0 else 0.0
            r["gross_margin_pct"] = round(r["total_gross_profit"] / rev * 100, 2) if rev > 0 else 0.0
            r["refund_rate_pct"] = round(r["total_refunds"] / units * 100, 2) if units > 0 else 0.0
        return {
            "date_range": f"{start_date.isoformat()} ~ {end_date.isoformat()}",
            "sites": rows,
        }
    finally:
        conn.close()


def get_ad_efficiency_breakdown(
    acos_threshold: float = 25.0,
    days: int = 7,
    site: Optional[str] = None,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """广告投放效率诊断：筛选高 ACOS（> 阈值）烧钱 SKU 与健康 SKU 拆解。"""
    summary = get_sales_summary(site=site, days=days, db_path=db_path)
    if "error" in summary:
        return summary
    over_budget = [x for x in summary["items"] if x["acos_pct"] > acos_threshold]
    over_budget.sort(key=lambda x: x["acos_pct"], reverse=True)
    return {
        "date_range": summary["date_range"],
        "acos_threshold_pct": acos_threshold,
        "overall_acos_pct": summary["totals"]["acos_pct"],
        "high_acos_count": len(over_budget),
        "high_acos_skus": over_budget,
    }


def get_refund_loss_diagnosis(
    refund_threshold: float = 10.0,
    days: int = 7,
    site: Optional[str] = None,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """退货率与负毛利亏损诊断：定位高退货或亏损 SKU。"""
    summary = get_sales_summary(site=site, days=days, db_path=db_path)
    if "error" in summary:
        return summary
    flagged = [
        x for x in summary["items"]
        if x["refund_rate_pct"] > refund_threshold or x["total_gross_profit"] < 0
    ]
    flagged.sort(key=lambda x: (x["total_gross_profit"], -x["refund_rate_pct"]))
    return {
        "date_range": summary["date_range"],
        "refund_threshold_pct": refund_threshold,
        "flagged_count": len(flagged),
        "flagged_skus": flagged,
    }


def get_supply_chain_inventory(
    site: Optional[str] = None,
    sku: Optional[str] = None,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """
    供应链库存口径穿透查询：
    - 剔除工厂直发海外仓且已计入 WMS 的采购单（防重复计数）
    - 剔除超 120 天陈年未关老单（防虚增在途/生产中库存）
    """
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        where_inv = ["1=1"]
        params_inv: list[Any] = []
        if site:
            where_inv.append("UPPER(wi.site) = UPPER(?)")
            params_inv.append(site.strip())
        if sku:
            where_inv.append("UPPER(wi.sku) = UPPER(?)")
            params_inv.append(sku.strip())

        inv_rows = cur.execute(
            f"""
            SELECT wi.site, wi.sku, p.name AS product_name, wi.warehouse_code,
                   wi.available_qty, wi.wms_in_transit_qty
            FROM warehouse_inventory wi
            JOIN products p ON wi.sku = p.sku
            WHERE {' AND '.join(where_inv)}
            ORDER BY wi.site, wi.sku
            """,
            params_inv,
        ).fetchall()

        where_po = ["status != 'closed'"]
        params_po: list[Any] = []
        if site:
            where_po.append("UPPER(site) = UPPER(?)")
            params_po.append(site.strip())
        if sku:
            where_po.append("UPPER(sku) = UPPER(?)")
            params_po.append(sku.strip())

        po_rows = cur.execute(
            f"""
            SELECT po_no, sku, site, qty, status, direct_to_wms, created_date, remark
            FROM purchase_orders
            WHERE {' AND '.join(where_po)}
            """,
            params_po,
        ).fetchall()

        today = datetime.now(timezone.utc).date()
        po_by_key: dict[tuple[str, str], dict[str, int]] = {}
        excluded_pos: list[dict[str, Any]] = []

        for po in po_rows:
            po_date = date.fromisoformat(po["created_date"])
            age_days = (today - po_date).days
            key = (po["site"], po["sku"])
            bucket = po_by_key.setdefault(key, {"extra_in_transit": 0, "in_production": 0, "planned": 0})

            if age_days > STALE_PO_DAYS:
                excluded_pos.append({
                    "po_no": po["po_no"],
                    "site": po["site"],
                    "sku": po["sku"],
                    "qty": po["qty"],
                    "reason": f"超过 {STALE_PO_DAYS} 天的陈年未关老单（已开单 {age_days} 天），已剔除防虚增",
                })
                continue

            if po["status"] == "shipped" and po["direct_to_wms"] == 1:
                excluded_pos.append({
                    "po_no": po["po_no"],
                    "site": po["site"],
                    "sku": po["sku"],
                    "qty": po["qty"],
                    "reason": "工厂直发海外仓，数量已包含在 WMS 在途中，已剔除防重复计数",
                })
                continue

            if po["status"] == "shipped":
                bucket["extra_in_transit"] += po["qty"]
            elif po["status"] == "in_production":
                bucket["in_production"] += po["qty"]
            elif po["status"] == "planned":
                bucket["planned"] += po["qty"]

        items = []
        for inv in inv_rows:
            key = (inv["site"], inv["sku"])
            po_info = po_by_key.get(key, {"extra_in_transit": 0, "in_production": 0, "planned": 0})
            true_in_transit = inv["wms_in_transit_qty"] + po_info["extra_in_transit"]
            total_supply = inv["available_qty"] + true_in_transit + po_info["in_production"] + po_info["planned"]
            items.append({
                "site": inv["site"],
                "sku": inv["sku"],
                "product_name": inv["product_name"],
                "warehouse_code": inv["warehouse_code"],
                "available_qty": inv["available_qty"],
                "true_in_transit_qty": true_in_transit,
                "in_production_qty": po_info["in_production"],
                "planned_qty": po_info["planned"],
                "total_supply_qty": total_supply,
            })

        return {
            "filter": {"site": site, "sku": sku},
            "totals": {
                "available_qty": sum(x["available_qty"] for x in items),
                "true_in_transit_qty": sum(x["true_in_transit_qty"] for x in items),
                "in_production_qty": sum(x["in_production_qty"] for x in items),
                "planned_qty": sum(x["planned_qty"] for x in items),
            },
            "items": items,
            "excluded_pos": excluded_pos,
        }
    finally:
        conn.close()
