"""
「AI 出设计 + 代码算数据」确定性 Excel 报表引擎与表格合计校验节点。

安全与防幻觉设计：
1. 大模型仅输出受 Pydantic 强契约约束的 ReportDesign JSON（严禁输出或执行动态代码）；
2. Python/openpyxl 从只读 SQLite 数仓查全量数据，行级比率与底部合计全部写入 Excel 原生动态公式（=SUM / =IF）；
3. 导出完成后自动执行 verify_excel_totals 校验明细行加总与数仓合计 0 偏差、动态公式完整无误。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Optional

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, Field

from plugins.ops_bi.anomaly_radar import scan_business_anomalies
from plugins.ops_bi.readonly_dw import DEFAULT_DW_PATH, PROJECT_ROOT, get_sales_summary

DEFAULT_EXPORT_DIR = os.path.join(PROJECT_ROOT, "exports")


class ReportDesign(BaseModel):
    """AI 允许输出的唯一结构化设计契约（严格白名单字段）。"""

    title: str = Field(default="跨境电商多站点经营诊断报表", description="报表主标题")
    site: Optional[str] = Field(default=None, description="筛选站点：US/DE/UK 或 null 表示全站")
    days: int = Field(default=7, ge=1, le=90, description="统计天数")
    acos_warn_threshold: float = Field(default=25.0, description="ACOS 标红预警阈值(%)")
    refund_warn_threshold: float = Field(default=10.0, description="退货率标红预警阈值(%)")
    include_anomaly_sheet: bool = Field(default=True, description="是否附带 28 天中位数异常雷达 Sheet")


def plan_report_design_with_ai(user_prompt: str, allow_llm: bool = True) -> tuple[ReportDesign, str]:
    """让模型根据自然语言输出 ReportDesign JSON；无 Key 或异常时平滑降级规则蓝图。"""
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
    model = os.getenv("LLM_MODEL", "deepseek-chat").strip()

    if not allow_llm or not api_key or api_key == "your_api_key_here":
        site = None
        for s in ("US", "DE", "UK"):
            if s in user_prompt.upper():
                site = s
                break
        days = 30 if "30" in user_prompt else (14 if "14" in user_prompt else 7)
        design = ReportDesign(
            title=f"跨境电商经营诊断报表（{site or '全站'} · 近{days}天）",
            site=site,
            days=days,
        )
        return design, "rule_fallback"

    try:
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=base_url)
        sys_msg = (
            "你是报表设计助手。请严格只输出一个 JSON 对象（不要任何 Markdown 代码块或多余文字），"
            "字段仅限：title(string), site('US'|'DE'|'UK'|null), days(int 1-90), "
            "acos_warn_threshold(float), refund_warn_threshold(float), include_anomaly_sheet(bool)。"
        )
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "system", "content": sys_msg}, {"role": "user", "content": user_prompt}],
            temperature=0.0,
        )
        raw = (resp.choices[0].message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`").replace("json", "", 1).strip()
        return ReportDesign(**json.loads(raw)), "ai_designed"
    except Exception:
        return plan_report_design_with_ai(user_prompt, allow_llm=False)


def verify_excel_totals(xlsx_path: str, expected_totals: dict[str, Any]) -> dict[str, Any]:
    """确定性表格合计自动校验节点：验证 Excel 动态公式存在且明细行聚合与数仓合计 0 偏差。"""
    wb = load_workbook(xlsx_path, data_only=False)
    ws = wb["经营明细与公式汇总"]
    max_row = ws.max_row
    total_row = max_row

    sum_units = 0
    sum_rev = 0.0
    sum_ad = 0.0
    sum_refund = 0
    sum_profit = 0.0
    for r in range(5, total_row):
        sum_units += int(ws.cell(r, 4).value or 0)
        sum_rev += float(ws.cell(r, 5).value or 0.0)
        sum_ad += float(ws.cell(r, 6).value or 0.0)
        sum_refund += int(ws.cell(r, 8).value or 0)
        sum_profit += float(ws.cell(r, 10).value or 0.0)

    formula_units = str(ws.cell(total_row, 4).value or "")
    formula_rev = str(ws.cell(total_row, 5).value or "")
    formula_acos = str(ws.cell(total_row, 7).value or "")

    errors: list[str] = []
    if not formula_units.startswith("=SUM("):
        errors.append("销量合计单元格缺少 =SUM() 动态公式")
    if not formula_rev.startswith("=SUM("):
        errors.append("营收合计单元格缺少 =SUM() 动态公式")
    if not formula_acos.startswith("=IF("):
        errors.append("ACOS 合计单元格缺少 =IF() 动态比率公式")
    if sum_units != expected_totals.get("total_units"):
        errors.append(f"销量合计偏差：表格明细 {sum_units} != 数仓 {expected_totals.get('total_units')}")
    if abs(round(sum_rev, 2) - round(float(expected_totals.get("total_revenue", 0.0)), 2)) > 0.02:
        errors.append(f"营收合计偏差：表格明细 {round(sum_rev,2)} != 数仓 {expected_totals.get('total_revenue')}")
    if abs(round(sum_profit, 2) - round(float(expected_totals.get("total_gross_profit", 0.0)), 2)) > 0.02:
        errors.append(f"毛利合计偏差：表格明细 {round(sum_profit,2)} != 数仓 {expected_totals.get('total_gross_profit')}")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "checked_rows": max(0, total_row - 5),
        "formulas_verified": [formula_units, formula_rev, formula_acos],
    }


def build_excel_from_design(
    design: ReportDesign,
    db_path: str = DEFAULT_DW_PATH,
    export_dir: str = DEFAULT_EXPORT_DIR,
) -> dict[str, Any]:
    """完全确定性的代码生表引擎：原生 Excel 动态公式 + 条件标红 + 自动合计校验。"""
    os.makedirs(export_dir, exist_ok=True)
    sales = get_sales_summary(site=design.site, days=design.days, db_path=db_path)
    items = sales.get("items", [])

    wb = Workbook()
    ws = wb.active
    ws.title = "经营明细与公式汇总"

    title_font = Font(name="Microsoft YaHei", size=14, bold=True, color="FFFFFF")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    body_font = Font(name="Microsoft YaHei", size=10, color="1E293B")
    bold_font = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")
    danger_font = Font(name="Microsoft YaHei", size=10, bold=True, color="B91C1C")

    title_fill = PatternFill("solid", fgColor="0F172A")
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    total_fill = PatternFill("solid", fgColor="E2E8F0")
    danger_fill = PatternFill("solid", fgColor="FEE2E2")
    zebra_fill = PatternFill("solid", fgColor="F8FAFC")

    thin = Side(style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:K1")
    ws["A1"] = design.title
    ws["A1"].font = title_font
    ws["A1"].fill = title_fill
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:K2")
    ws["A2"] = (
        f"统计区间：{sales.get('date_range', '-')} | 站点：{design.site or 'ALL'} | "
        f"预警阈值：ACOS > {design.acos_warn_threshold}% 或 退货率 > {design.refund_warn_threshold}% 或 毛利 < 0 自动标红"
    )
    ws["A2"].font = Font(name="Microsoft YaHei", size=9, color="475569")
    ws.row_dimensions[2].height = 20

    headers = [
        "站点", "SKU", "商品名称", "销量(件)", "营收($)",
        "广告费($)", "ACOS", "退货(件)", "退货率", "毛利($)", "毛利率",
    ]
    header_row = 4
    for col_idx, h in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_idx, value=h)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border
    ws.row_dimensions[header_row].height = 24

    data_start = header_row + 1
    for i, item in enumerate(items):
        r = data_start + i
        row_values = [
            item["site"],
            item["sku"],
            item["product_name"],
            item["total_units"],
            item["total_revenue"],
            item["total_ad_spend"],
            f"=IF(E{r}>0,F{r}/E{r},0)",
            item["total_refunds"],
            f"=IF(D{r}>0,H{r}/D{r},0)",
            item["total_gross_profit"],
            f"=IF(E{r}>0,J{r}/E{r},0)",
        ]
        for c_idx, val in enumerate(row_values, start=1):
            cell = ws.cell(row=r, column=c_idx, value=val)
            cell.font = body_font
            cell.border = border
            if i % 2 == 1:
                cell.fill = zebra_fill
            if c_idx in (1, 2):
                cell.alignment = Alignment(horizontal="center")
            elif c_idx in (4, 8):
                cell.number_format = "#,##0"
            elif c_idx in (5, 6, 10):
                cell.number_format = "$#,##0.00"
            elif c_idx in (7, 9, 11):
                cell.number_format = "0.00%"

        if item["acos_pct"] > design.acos_warn_threshold:
            ws.cell(r, 7).fill = danger_fill
            ws.cell(r, 7).font = danger_font
        if item["refund_rate_pct"] > design.refund_warn_threshold:
            ws.cell(r, 9).fill = danger_fill
            ws.cell(r, 9).font = danger_font
        if item["total_gross_profit"] < 0:
            ws.cell(r, 10).fill = danger_fill
            ws.cell(r, 10).font = danger_font

    data_end = data_start + len(items) - 1
    total_row = data_end + 1 if items else data_start
    total_values = [
        "合计",
        f"{len(items)} 项",
        "公式自动汇总",
        f"=SUM(D{data_start}:D{data_end})" if items else 0,
        f"=SUM(E{data_start}:E{data_end})" if items else 0,
        f"=SUM(F{data_start}:F{data_end})" if items else 0,
        f"=IF(E{total_row}>0,F{total_row}/E{total_row},0)",
        f"=SUM(H{data_start}:H{data_end})" if items else 0,
        f"=IF(D{total_row}>0,H{total_row}/D{total_row},0)",
        f"=SUM(J{data_start}:J{data_end})" if items else 0,
        f"=IF(E{total_row}>0,J{total_row}/E{total_row},0)",
    ]
    for c_idx, val in enumerate(total_values, start=1):
        cell = ws.cell(row=total_row, column=c_idx, value=val)
        cell.font = bold_font
        cell.fill = total_fill
        cell.border = border
        if c_idx in (4, 8):
            cell.number_format = "#,##0"
        elif c_idx in (5, 6, 10):
            cell.number_format = "$#,##0.00"
        elif c_idx in (7, 9, 11):
            cell.number_format = "0.00%"

    col_widths = [10, 16, 26, 12, 14, 14, 11, 12, 11, 14, 11]
    for idx, w in enumerate(col_widths, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = w

    if design.include_anomaly_sheet:
        radar = scan_business_anomalies(site=design.site, db_path=db_path)
        ws2 = wb.create_sheet("28天中位数异常雷达")
        h2 = ["严重级别", "异常类型", "站点", "SKU", "商品名称", "28天中位数基线", "近2日均值", "诊断详情"]
        for ci, hv in enumerate(h2, start=1):
            c = ws2.cell(1, ci, hv)
            c.font = header_font
            c.fill = header_fill
            c.border = border
        for ri, anom in enumerate(radar.get("anomalies", []), start=2):
            vals = [
                anom["severity"], anom["type"], anom["site"], anom["sku"],
                anom["product_name"], anom["baseline_median"], anom["recent_avg"], anom["detail"],
            ]
            for ci, v in enumerate(vals, start=1):
                c = ws2.cell(ri, ci, v)
                c.font = danger_font if anom["severity"] == "HIGH" and ci in (1, 2) else body_font
                c.border = border

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    fname = f"ops_bi_report_{design.site or 'ALL'}_{design.days}d_{ts}.xlsx"
    out_path = os.path.join(export_dir, fname)
    wb.save(out_path)

    totals_check = verify_excel_totals(out_path, sales.get("totals", {}))
    return {
        "ok": totals_check["passed"],
        "filename": fname,
        "filepath": out_path,
        "design": design.model_dump(),
        "totals": sales.get("totals", {}),
        "totals_verification": totals_check,
    }
