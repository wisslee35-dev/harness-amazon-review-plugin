"""
LAOWU AGI · 项目一（Amazon 评论双引擎洞察）标准 FastMCP 服务。
通过 stdio 挂载至 LAOWU AGI (dsh mcp-manager)，暴露 8 项确定性业务工具。
"""

from __future__ import annotations

import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from dotenv import load_dotenv
from mcp.server.mcpserver import MCPServer

from harness_core.sandbox import list_sandbox_files
from plugins.amazon_review.analyzer import compute_stratified_insights
from plugins.amazon_review.chrome_bridge import ensure_chrome_bridge_started
from plugins.amazon_review.db import (
    DEFAULT_DB_PATH,
    create_crawl_task,
    get_crawl_task,
    list_crawl_tasks,
    list_products,
    query_reviews,
)
from plugins.amazon_review.exporter import EXPORT_DIR, export_insight_bundle
from plugins.amazon_review.fallback_scheduler import FallbackScheduler
from plugins.amazon_review.playwright_crawler import crawl_and_ingest_amazon_reviews, parse_amazon_url_or_asin
from plugins.amazon_review.rate_limit_scheduler import get_scheduler_status
from plugins.amazon_review.tools import _write_markdown_report

load_dotenv(os.path.join(ROOT, ".env"))

mcp = MCPServer("laowu-amazon-review")
_scheduler = FallbackScheduler()
_EXPORT_DIR = os.path.join(ROOT, "exports")


@mcp.tool()
def list_amazon_products() -> str:
    """列出本地已采集入库的所有 Amazon 竞品 ASIN、站点、商品标题、评论数与抽取状态（当前含 8 个真实竞品 1,825 条评论）。"""
    products = list_products(db_path=DEFAULT_DB_PATH)
    return json.dumps(
        {
            "count": len(products),
            "products": [
                {
                    "asin": p["asin"],
                    "site": p["site"],
                    "title": p["title"],
                    "raw_count": p["raw_count"],
                    "extracted_count": p["extracted_count"],
                }
                for p in products
            ],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def dispatch_chrome_deep_crawl(
    url_or_asin: str,
    site: str = "",
    keywords: str = "",
    max_pages_per_slice: int = 10,
) -> str:
    """下发 Chrome MV3「子变体拆分 + 多星级 5 层切片」深度采集任务（用户要求爬取全部/深度评论时必须优先调用！调用时请根据商品品类与站点语言在 keywords 中传入 8~15 个精准品类词，逗号分隔；严禁再调 playwright MCP 开无 Cookie 空白浏览器）。"""
    try:
        asin, detected_site, domain = parse_amazon_url_or_asin(url_or_asin, default_site=site or "DE")
    except ValueError as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    bridge = ensure_chrome_bridge_started(db_path=DEFAULT_DB_PATH)
    kw_list = [k.strip() for k in keywords.replace("，", ",").split(",") if k.strip()] if keywords else []
    task = create_crawl_task(
        asin=asin,
        site=detected_site,
        origin=f"https://www.{domain}",
        keywords=kw_list,
        max_pages_per_slice=max(1, min(10, int(max_pages_per_slice or 10))),
        db_path=DEFAULT_DB_PATH,
    )
    return json.dumps(
        {
            "ok": True,
            "task": task,
            "bridge": bridge,
            "next_step": (
                f"已下发深度采集任务 {task['task_id']}（{asin} · {detected_site}，品类关键词 {len(kw_list)} 个），本地 8015 桥接已就绪。"
                "【严禁再去调用通用 playwright MCP（browser_navigate）打开空白浏览器！】"
                "请保持本机已登录 Amazon 的 Chrome 打开且加载 v1.4.0 扩展（扩展将自动认领、自动探测子变体 ASIN 并边采边回传 SQLite）；"
                f"请直接调用 check_crawl_task_status('{task['task_id']}') 查看实时进度。"
            ),
        },
        ensure_ascii=False,
    )


@mcp.tool()
def check_crawl_task_status(task_id: str = "") -> str:
    """查询 Chrome MV3 深度采集任务的实时进度、状态与 SQLite 最新入库评论条数（不传 task_id 则列出最近任务）。"""
    if task_id.strip():
        task = get_crawl_task(task_id.strip(), db_path=DEFAULT_DB_PATH)
        if not task:
            return json.dumps({"ok": False, "error": f"未找到任务 {task_id}"}, ensure_ascii=False)
        ins = compute_stratified_insights(task["asin"], db_path=DEFAULT_DB_PATH)
        return json.dumps(
            {
                "ok": True,
                "task": task,
                "db_total_analyzed": ins.get("total_analyzed", 0) if ins.get("exists") else 0,
                "avg_stars_corrected": ins.get("avg_stars_corrected", 0) if ins.get("exists") else 0,
            },
            ensure_ascii=False,
        )
    tasks = list_crawl_tasks(limit=8, db_path=DEFAULT_DB_PATH)
    return json.dumps({"ok": True, "count": len(tasks), "tasks": tasks}, ensure_ascii=False)


@mcp.tool()
def crawl_amazon_product_reviews(url_or_asin: str, site: str = "", max_reviews: int = 25) -> str:
    """快速公开页预览抓取（Playwright 无头模式仅抓约 8~25 条详情页评论）；如需大批量深度采集全部可用评论，请改调 dispatch_chrome_deep_crawl！"""
    res = crawl_and_ingest_amazon_reviews(
        url_or_asin=url_or_asin,
        site=site,
        max_reviews=max(5, min(int(max_reviews), 50)),
        db_path=DEFAULT_DB_PATH,
        scheduler=_scheduler,
    )
    return json.dumps(res, ensure_ascii=False)


@mcp.tool()
def get_stratified_review_insights(asin: str) -> str:
    """获取指定 ASIN 的确定性统计学分层加权纠偏分析结果（原始均星 vs 纠偏均星、核心关注点、1-2 星差评痛点、变体拆解）。"""
    ins = compute_stratified_insights(asin.strip().upper(), db_path=DEFAULT_DB_PATH)
    if not ins.get("exists"):
        return json.dumps({"ok": False, "error": f"未找到 ASIN {asin}"}, ensure_ascii=False)
    return json.dumps(
        {
            "ok": True,
            "asin": ins["asin"],
            "site": ins["site"],
            "title": ins["title"],
            "total_analyzed": ins["total_analyzed"],
            "avg_stars_raw": ins["avg_stars_raw"],
            "avg_stars_corrected": ins["avg_stars_corrected"],
            "negative_count": ins["negative_count"],
            "vp_pct": ins["vp_summary"]["vp_pct"],
            "top_focus_corrected": ins["by_key_focus"][:8],
            "negative_focus_breakdown": ins["negative_focus_breakdown"][:6],
            "top_variants": ins["by_variant"][:6],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def search_amazon_reviews(asin: str, only_negative: bool = True, limit: int = 5) -> str:
    """检索指定 ASIN 的评论原文与中文译文（默认仅 1-2 星差评，按高赞排序，提供产品改进真实证据）。"""
    res = query_reviews(
        asin=asin.strip().upper(),
        only_negative=only_negative,
        page=1,
        page_size=max(1, min(int(limit), 15)),
        db_path=DEFAULT_DB_PATH,
    )
    return json.dumps(
        {
            "asin": asin.upper(),
            "total_matched": res["total"],
            "items": [
                {
                    "review_id": r["review_id"],
                    "stars": r["stars"],
                    "variant": r["variant"],
                    "helpful_votes": r["helpful_votes"],
                    "title": r["title"],
                    "body": r["body"][:260],
                    "body_zh": (r.get("body_zh") or "")[:260],
                }
                for r in res["items"]
            ],
        },
        ensure_ascii=False,
    )


@mcp.tool()
def export_amazon_report(asin: str) -> str:
    """为指定 ASIN 一键导出 Excel（4-Sheet 交叉表）、离线 HTML 与 Markdown 三合一研报至 exports/ 沙箱目录。"""
    target = asin.strip().upper()
    bundle = export_insight_bundle(target, db_path=DEFAULT_DB_PATH, export_dir=_EXPORT_DIR)
    ins = compute_stratified_insights(target, db_path=DEFAULT_DB_PATH)
    md_name = _write_markdown_report(ins, export_dir=_EXPORT_DIR)
    return json.dumps(
        {
            "ok": True,
            "asin": target,
            "export_dir": _EXPORT_DIR,
            "excel_filename": bundle["excel_filename"],
            "html_filename": bundle["html_filename"],
            "markdown_filename": md_name,
        },
        ensure_ascii=False,
    )


@mcp.tool()
def check_rate_limit_pool() -> str:
    """查询多账号防限流 Profile 调度池状态（健康槽位数、180s->360s->600s 冷却退避与轮换日志）。"""
    return json.dumps(get_scheduler_status(db_path=DEFAULT_DB_PATH), ensure_ascii=False)


@mcp.tool()
def inspect_fallback_scheduler_plan() -> str:
    """查询 Playwright 三级防风控降级调度器（L1 直连 -> L2 换身份公开页 -> L3 拟人降频）的实时状态。"""
    return json.dumps(_scheduler.get_status_snapshot(), ensure_ascii=False)


@mcp.tool()
def list_sandbox_reports() -> str:
    """列出 exports/ 与 workspace/ 沙箱目录中已生成的所有研报与工作区文件。"""
    return json.dumps(
        {
            "exports": list_sandbox_files("exports", base_dir=ROOT),
            "workspace": list_sandbox_files("workspace", base_dir=ROOT),
        },
        ensure_ascii=False,
    )


if __name__ == "__main__":
    ensure_chrome_bridge_started(db_path=DEFAULT_DB_PATH)
    mcp.run(transport="stdio")
