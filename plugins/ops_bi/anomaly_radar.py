"""
28 天滚动中位数无人值守异常雷达。

为什么用 28 天滚动中位数基线？
- 28 天覆盖 4 个完整自然周，平滑周末/工作日周期性波动；
- 中位数对大促/单日断货等偶发极值不敏感，基线比均值稳健得多。
"""

from __future__ import annotations

import statistics
from datetime import date, timedelta
from typing import Any, Optional

from plugins.ops_bi.readonly_dw import DEFAULT_DW_PATH, get_readonly_conn


def scan_business_anomalies(
    site: Optional[str] = None,
    recent_days: int = 2,
    baseline_days: int = 28,
    db_path: str = DEFAULT_DW_PATH,
) -> dict[str, Any]:
    """
    对比最近 recent_days 天均值与前 baseline_days 天滚动中位数基线，自动扫描 4 类经营异常：
    1. 销量骤降（低于基线 50%）
    2. 广告 ACOS 飙升（高于基线 1.8 倍且 > 25%）
    3. 退货率飙升（高于基线 2.0 倍且 > 10%）
    4. 毛利转负（近两日日均毛利 < 0）
    """
    conn = get_readonly_conn(db_path)
    try:
        cur = conn.cursor()
        max_row = cur.execute("SELECT MAX(biz_date) AS max_d FROM daily_sales").fetchone()
        if not max_row or not max_row["max_d"]:
            return {"error": "数仓暂无数据"}

        end_date = date.fromisoformat(max_row["max_d"])
        recent_start = end_date - timedelta(days=recent_days - 1)
        baseline_end = recent_start - timedelta(days=1)
        baseline_start = baseline_end - timedelta(days=baseline_days - 1)

        where = ["ds.biz_date BETWEEN ? AND ?"]
        params: list[Any] = [baseline_start.isoformat(), end_date.isoformat()]
        if site:
            where.append("UPPER(ds.site) = UPPER(?)")
            params.append(site.strip())

        rows = cur.execute(
            f"""
            SELECT ds.biz_date, ds.site, ds.sku, p.name AS product_name,
                   ds.units_sold, ds.revenue, ds.ad_spend, ds.refund_units, ds.gross_profit
            FROM daily_sales ds
            JOIN products p ON ds.sku = p.sku
            WHERE {' AND '.join(where)}
            ORDER BY ds.site, ds.sku, ds.biz_date
            """,
            params,
        ).fetchall()

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            key = (r["site"], r["sku"])
            entry = grouped.setdefault(
                key,
                {"site": r["site"], "sku": r["sku"], "product_name": r["product_name"], "baseline": [], "recent": []},
            )
            d = date.fromisoformat(r["biz_date"])
            if d >= recent_start:
                entry["recent"].append(dict(r))
            else:
                entry["baseline"].append(dict(r))

        anomalies: list[dict[str, Any]] = []
        for entry in grouped.values():
            base = entry["baseline"]
            rec = entry["recent"]
            if len(base) < 7 or not rec:
                continue

            base_units_med = statistics.median([x["units_sold"] for x in base])
            rec_units_avg = round(statistics.mean([x["units_sold"] for x in rec]), 2)

            base_acos_med = statistics.median(
                [(x["ad_spend"] / x["revenue"] * 100) if x["revenue"] > 0 else 0.0 for x in base]
            )
            rec_acos_avg = round(
                statistics.mean([(x["ad_spend"] / x["revenue"] * 100) if x["revenue"] > 0 else 0.0 for x in rec]), 2
            )

            base_refund_med = statistics.median(
                [(x["refund_units"] / x["units_sold"] * 100) if x["units_sold"] > 0 else 0.0 for x in base]
            )
            rec_refund_avg = round(
                statistics.mean([(x["refund_units"] / x["units_sold"] * 100) if x["units_sold"] > 0 else 0.0 for x in rec]),
                2,
            )

            rec_profit_avg = round(statistics.mean([x["gross_profit"] for x in rec]), 2)

            if base_units_med > 0 and rec_units_avg < base_units_med * 0.5:
                drop_pct = round((1 - rec_units_avg / base_units_med) * 100, 1)
                anomalies.append({
                    "severity": "HIGH",
                    "type": "销量骤降",
                    "site": entry["site"],
                    "sku": entry["sku"],
                    "product_name": entry["product_name"],
                    "baseline_median": round(base_units_med, 2),
                    "recent_avg": rec_units_avg,
                    "detail": f"近{recent_days}日均销量 {rec_units_avg} 件，较28天中位数 {round(base_units_med, 1)} 件下降 {drop_pct}%",
                })

            if rec_acos_avg > 25.0 and base_acos_med > 0 and rec_acos_avg > base_acos_med * 1.8:
                anomalies.append({
                    "severity": "HIGH",
                    "type": "广告ACOS飙升",
                    "site": entry["site"],
                    "sku": entry["sku"],
                    "product_name": entry["product_name"],
                    "baseline_median": round(base_acos_med, 2),
                    "recent_avg": rec_acos_avg,
                    "detail": f"近{recent_days}日平均 ACOS 达 {rec_acos_avg}%，远高于28天中位数 {round(base_acos_med, 2)}%",
                })

            if rec_refund_avg > 10.0 and rec_refund_avg > max(base_refund_med * 2.0, 10.0):
                anomalies.append({
                    "severity": "MEDIUM",
                    "type": "退货率飙升",
                    "site": entry["site"],
                    "sku": entry["sku"],
                    "product_name": entry["product_name"],
                    "baseline_median": round(base_refund_med, 2),
                    "recent_avg": rec_refund_avg,
                    "detail": f"近{recent_days}日平均退货率达 {rec_refund_avg}%，高于28天中位数 {round(base_refund_med, 2)}%",
                })

            if rec_profit_avg < 0:
                anomalies.append({
                    "severity": "HIGH",
                    "type": "毛利转负",
                    "site": entry["site"],
                    "sku": entry["sku"],
                    "product_name": entry["product_name"],
                    "baseline_median": round(statistics.median([x["gross_profit"] for x in base]), 2),
                    "recent_avg": rec_profit_avg,
                    "detail": f"近{recent_days}日日均毛利为 {rec_profit_avg}，已出现亏损",
                })

        return {
            "baseline_window": f"{baseline_start.isoformat()} ~ {baseline_end.isoformat()}",
            "recent_window": f"{recent_start.isoformat()} ~ {end_date.isoformat()}",
            "anomaly_count": len(anomalies),
            "anomalies": anomalies,
        }
    finally:
        conn.close()
