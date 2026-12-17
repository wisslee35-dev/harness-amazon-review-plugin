"""
多维交叉分析 Excel（4 Sheet）+ 零依赖离线交互 HTML 研报导出器。
"""

import html
import os
import sys
from datetime import datetime, timezone
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from plugins.amazon_review.analyzer import compute_stratified_insights
from plugins.amazon_review.db import DEFAULT_DB_PATH, get_conn

if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(sys.executable)
else:
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
EXPORT_DIR = os.path.join(BASE_DIR, "exports")


def _style_header(ws, headers: list[str], fill_hex: str = "1E3A8A") -> None:
    ws.append(headers)
    fill = PatternFill("solid", fgColor=fill_hex)
    font = Font(color="FFFFFF", bold=True)
    for idx in range(1, len(headers) + 1):
        cell = ws.cell(row=ws.max_row, column=idx)
        cell.fill = fill
        cell.font = font
        cell.alignment = Alignment(horizontal="center", vertical="center")


def export_insight_bundle(
    asin: str,
    db_path: str = DEFAULT_DB_PATH,
    export_dir: str = EXPORT_DIR,
) -> dict[str, Any]:
    os.makedirs(export_dir, exist_ok=True)
    asin_clean = asin.strip().upper()
    insights = compute_stratified_insights(asin_clean, db_path=db_path)
    if not insights.get("exists") or insights.get("total_analyzed", 0) == 0:
        raise ValueError(f"ASIN {asin_clean} 暂无可导出的分析数据，请先采集/导入并执行洞察抽取。")

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    xlsx_name = f"amazon_insight_{asin_clean}_{ts}.xlsx"
    html_name = f"amazon_insight_{asin_clean}_{ts}.html"
    xlsx_path = os.path.join(export_dir, xlsx_name)
    html_path = os.path.join(export_dir, html_name)

    # ---------- 1. 生成多 Sheet Excel ----------
    wb = Workbook()

    # Sheet 1: 竞品总览与分层加权纠偏表
    ws1 = wb.active
    ws1.title = "01_总览与分层权重"
    ws1.append(["竞品 ASIN", insights["asin"], "站点", insights["site"]])
    ws1.append(["商品标题", insights["title"], "分析品类 Schema", insights["category_schema"]])
    ws1.append(["已分析评论数", insights["total_analyzed"], "是否启用站内真实星级纠偏", "是" if insights["weighting_applied"] else "否（等权）"])
    vp = insights["vp_summary"]
    ws1.append(["VP 认证占比", f"{vp['vp_pct']}%", "VP 均星 / 非VP 均星", f"{vp['vp_avg_stars']} / {vp['non_vp_avg_stars']}"])
    ws1.append([])
    _style_header(ws1, ["星级", "样本条数", "样本占比(%)", "站内真实占比(%)", "纠偏权重(True/Sample)"])
    for w in insights["star_weights"]:
        ws1.append([f"{w['stars']} 星", w["sample_count"], w["sample_pct"], w["true_site_pct"], w["weight"]])

    # Sheet 2: 核心维度纠偏对比
    ws2 = wb.create_sheet("02_人群与痛点纠偏")
    _style_header(ws2, ["分析维度", "标签", "原始条数", "原始样本占比(%)", "分层加权校正占比(%)", "偏差修正(百分点)"])
    dim_map = [
        ("核心关注点/痛点", insights["by_key_focus"]),
        ("实际使用人群", insights["by_user_role"]),
        ("购买者角色", insights["by_buyer_role"]),
        ("使用场景", insights["by_usage_scene"]),
        ("证据确定性", insights["by_evidence"]),
    ]
    for dim_label, items in dim_map:
        for it in items:
            ws2.append([dim_label, it["label"], it["raw_count"], it["raw_pct"], it["corrected_pct"], it["bias_delta_pct"]])

    # Sheet 3: 变体交叉拆解
    ws3 = wb.create_sheet("03_变体痛点拆解")
    _style_header(ws3, ["变体(Color/Size)", "样本数", "平均星级", "1-2星差评率(%)", "高频痛点/关注点"])
    for v in insights["by_variant"]:
        ws3.append([v["variant"], v["sample_count"], v["avg_stars"], v["negative_rate_pct"], v["top_issue_or_focus"]])

    # Sheet 4: 原始评论 + AI 标签明细
    ws4 = wb.create_sheet("04_评论与AI标签明细")
    _style_header(
        ws4,
        ["Review ID", "星级", "语种", "日期", "有用票", "VP认证", "变体", "购买者", "使用者", "证据类型", "使用场景", "核心关注点", "情感", "标题", "评论正文", "中文译文"],
    )
    conn = get_conn(db_path)
    try:
        rows = conn.execute(
            """
            SELECT r.review_id, r.stars, COALESCE(t.detected_lang, '') AS detected_lang,
                   r.review_date, r.helpful_votes, r.verified_purchase,
                   r.variant, e.buyer_role, e.user_role, e.evidence_type, e.usage_scene,
                   e.key_focus, e.sentiment, r.title, r.body, COALESCE(t.body_zh, '') AS body_zh
            FROM raw_reviews r
            JOIN ai_extractions e ON r.review_id = e.review_id
            LEFT JOIN review_translations t ON r.review_id = t.review_id
            WHERE r.asin = ?
            ORDER BY r.stars ASC, r.helpful_votes DESC
            """,
            (asin_clean,),
        ).fetchall()
        for r in rows:
            ws4.append(
                [
                    r["review_id"],
                    r["stars"],
                    r["detected_lang"],
                    r["review_date"],
                    r["helpful_votes"],
                    "VP" if r["verified_purchase"] else "Non-VP",
                    r["variant"],
                    r["buyer_role"],
                    r["user_role"],
                    r["evidence_type"],
                    r["usage_scene"],
                    r["key_focus"],
                    r["sentiment"],
                    r["title"],
                    r["body"],
                    r["body_zh"],
                ]
            )
    finally:
        conn.close()

    for ws in (ws1, ws2, ws3, ws4):
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 12), 48)

    wb.save(xlsx_path)

    # ---------- 2. 生成零依赖离线 HTML 研报 ----------
    focus_rows = "".join(
        f"<tr><td>{html.escape(x['label'])}</td><td>{x['raw_count']}</td>"
        f"<td>{x['raw_pct']}%</td><td><b>{x['corrected_pct']}%</b></td>"
        f"<td style='color:{'#dc2626' if x['bias_delta_pct'] < 0 else '#16a34a'}'>{x['bias_delta_pct']:+.2f}%</td></tr>"
        for x in insights["by_key_focus"]
    )
    variant_rows = "".join(
        f"<tr><td>{html.escape(v['variant'])}</td><td>{v['sample_count']}</td>"
        f"<td>{v['avg_stars']}</td><td>{v['negative_rate_pct']}%</td>"
        f"<td>{html.escape(v['top_issue_or_focus'])}</td></tr>"
        for v in insights["by_variant"]
    )
    weight_rows = "".join(
        f"<tr><td>{w['stars']} ★</td><td>{w['sample_count']}</td><td>{w['sample_pct']}%</td>"
        f"<td>{w['true_site_pct']}%</td><td>{w['weight']}x</td></tr>"
        for w in insights["star_weights"]
    )

    html_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<title>Amazon 竞品评论洞察研报 · {html.escape(asin_clean)}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 1080px; margin: 28px auto; padding: 0 20px; color: #0f172a; background: #f8fafc; }}
  .card {{ background: #fff; border: 1px solid #e2e8f0; border-radius: 12px; padding: 20px; margin-bottom: 18px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }}
  h1 {{ margin: 0 0 8px; font-size: 22px; }}
  h2 {{ margin: 0 0 12px; font-size: 16px; color: #1e3a8a; }}
  .meta {{ color: #475569; font-size: 13px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ border-bottom: 1px solid #e2e8f0; padding: 8px 10px; text-align: left; }}
  th {{ background: #f1f5f9; color: #334155; }}
</style>
</head>
<body>
  <div class="card">
    <h1>Amazon 竞品评论人群画像与分层纠偏研报</h1>
    <div class="meta">ASIN: <b>{html.escape(asin_clean)}</b> | 站点: {html.escape(insights['site'])} | 商品: {html.escape(insights['title'])} | 有效样本: <b>{insights['total_analyzed']}</b> | 分层纠偏: <b>{'已启用' if insights['weighting_applied'] else '等权（未提供站内星级占比）'}</b></div>
  </div>
  <div class="card">
    <h2>一、核心关注点与痛点（原始占比 vs 分层加权校正占比）</h2>
    <table><thead><tr><th>核心关注点</th><th>原始条数</th><th>原始占比</th><th>纠偏后真实占比</th><th>偏差修正</th></tr></thead><tbody>{focus_rows}</tbody></table>
  </div>
  <div class="card">
    <h2>二、变体（Color/Size）差评定位</h2>
    <table><thead><tr><th>变体</th><th>样本数</th><th>均星</th><th>1-2星差评率</th><th>高频痛点/关注点</th></tr></thead><tbody>{variant_rows}</tbody></table>
  </div>
  <div class="card">
    <h2>三、统计学分层加权系数表</h2>
    <table><thead><tr><th>星级</th><th>样本数</th><th>样本占比</th><th>站内真实占比</th><th>权重系数</th></tr></thead><tbody>{weight_rows}</tbody></table>
  </div>
</body>
</html>
"""
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_doc)

    return {
        "asin": asin_clean,
        "excel_filename": xlsx_name,
        "html_filename": html_name,
        "excel_path": xlsx_path,
        "html_path": html_path,
        "total_analyzed": insights["total_analyzed"],
    }
