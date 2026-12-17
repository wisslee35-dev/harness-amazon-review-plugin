"""
Amazon 评论洞察插件的确定性 Tool 集（供 LangChain Deep Agents 自主编排调用）。

贯彻「算术归代码，解读归 AI」：
所有产品列表、分层加权纠偏、差评原文检索、Excel/HTML/MD 研报导出、限流池与降级状态
均由本模块中的确定性 Python 函数计算并返回结构化 JSON。
"""

from __future__ import annotations

import json
import os
from typing import Any

from langchain_core.tools import tool

from harness_core.sandbox import PROJECT_ROOT, list_sandbox_files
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


def _write_markdown_report(insights: dict[str, Any], export_dir: str) -> str:
    """生成 Markdown 研报并落盘至受控 exports/ 沙箱。"""
    os.makedirs(export_dir, exist_ok=True)
    asin = insights["asin"]
    md_name = f"{asin}_insight_report.md"
    md_path = os.path.join(export_dir, md_name)

    lines = [
        f"# Amazon 竞品评论洞察研报 · `{asin}`",
        "",
        f"- **商品标题**：{insights.get('title', '')}",
        f"- **站点**：{insights.get('site', '')}",
        f"- **已分析评论数**：{insights.get('total_analyzed', 0)}",
        f"- **样本原始均星**：{insights.get('avg_stars_raw', 0)}★",
        f"- **分层加权纠偏均星**：**{insights.get('avg_stars_corrected', 0)}★**",
        f"- **1-2 星差评数**：{insights.get('negative_count', 0)}",
        f"- **VP 真实购买占比**：{insights.get('vp_summary', {}).get('vp_pct', 0)}%",
        "",
        "## 核心关注点（分层加权纠偏后）",
        "",
    ]
    for item in insights.get("by_key_focus", [])[:8]:
        sample_cnt = item.get("raw_count", item.get("count", 0))
        lines.append(f"- **{item['label']}**：纠偏占比 `{item['corrected_pct']}%`（样本 {sample_cnt} 条）")

    lines.extend(["", "## 1-2 星差评集中痛点", ""])
    for item in insights.get("negative_focus_breakdown", [])[:6]:
        neg_cnt = item.get("count", item.get("raw_count", 0))
        lines.append(f"- **{item['label']}**：{neg_cnt} 条（占差评 `{item['pct_of_negative']}%`）")

    lines.extend(["", "## 变体差评拆解", ""])
    for v in insights.get("by_variant", [])[:8]:
        v_cnt = v.get("sample_count", v.get("count", v.get("raw_count", 0)))
        lines.append(
            f"- `{v['variant']}`：样本 {v_cnt} 条，均星 `{v['avg_stars']}★`，差评率 `{v['negative_rate_pct']}%`"
        )

    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return md_name


def build_amazon_review_tools(
    db_path: str = DEFAULT_DB_PATH,
    export_dir: str = EXPORT_DIR,
    sandbox_root: str = PROJECT_ROOT,
    fallback_scheduler: FallbackScheduler | None = None,
) -> list[Any]:
    """构造绑定指定数据库与沙箱目录的 LangChain Tool 列表。"""
    scheduler = fallback_scheduler or FallbackScheduler()

    @tool
    def list_amazon_products() -> str:
        """列出本地数据库已采集入库的所有 Amazon 竞品 ASIN、站点、商品标题、原文数和已抽取评论数。"""
        products = list_products(db_path=db_path)
        payload = [
            {
                "asin": p["asin"],
                "site": p["site"],
                "title": p["title"],
                "raw_count": p["raw_count"],
                "extracted_count": p["extracted_count"],
            }
            for p in products
        ]
        return json.dumps({"count": len(payload), "products": payload}, ensure_ascii=False)

    @tool
    def get_stratified_review_insights(asin: str) -> str:
        """获取指定 ASIN 的确定性统计学分层加权纠偏分析结果（含原始均星、纠偏均星、核心关注点、1-2 星差评痛点、人群场景与变体拆解）。"""
        ins = compute_stratified_insights(asin.strip().upper(), db_path=db_path)
        if not ins.get("exists"):
            return json.dumps({"ok": False, "error": f"未找到 ASIN {asin} 的入库记录"}, ensure_ascii=False)
        compact = {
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
        }
        return json.dumps(compact, ensure_ascii=False)

    @tool
    def search_amazon_reviews(asin: str, only_negative: bool = True, limit: int = 5) -> str:
        """检索指定 ASIN 的评论原文与中文译文（默认仅看 1-2 星差评，按点赞数优先，用于给结论提供真实证据）。"""
        safe_limit = max(1, min(int(limit), 15))
        res = query_reviews(
            asin=asin.strip().upper(),
            only_negative=only_negative,
            page=1,
            page_size=safe_limit,
            db_path=db_path,
        )
        items = [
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
        ]
        return json.dumps({"asin": asin.upper(), "total_matched": res["total"], "items": items}, ensure_ascii=False)

    @tool
    def export_amazon_report(asin: str) -> str:
        """为指定 ASIN 一键导出 Excel（4-Sheet 交叉表）、离线 HTML 与 Markdown 三合一研报至 exports/ 沙箱目录。"""
        target = asin.strip().upper()
        bundle = export_insight_bundle(target, db_path=db_path, export_dir=export_dir)
        ins = compute_stratified_insights(target, db_path=db_path)
        md_name = _write_markdown_report(ins, export_dir=export_dir)
        return json.dumps(
            {
                "ok": True,
                "asin": target,
                "excel_filename": bundle["excel_filename"],
                "html_filename": bundle["html_filename"],
                "markdown_filename": md_name,
            },
            ensure_ascii=False,
        )

    @tool
    def check_rate_limit_pool() -> str:
        """查询多账号防限流 Profile 调度池状态（活跃槽位数、冷却退避状态与最近轮换记录）。"""
        st = get_scheduler_status(db_path=db_path)
        return json.dumps(st, ensure_ascii=False)

    @tool
    def inspect_fallback_scheduler_plan() -> str:
        """查询 Playwright 三级防风控降级调度器（L1 直连 -> L2 换身份公开页 -> L3 拟人降频）的实时健康度与冷却阶梯。"""
        return json.dumps(scheduler.get_status_snapshot(), ensure_ascii=False)

    @tool
    def list_sandbox_reports() -> str:
        """列出受控沙箱目录 exports/ 与 workspace/ 中现有的研报与工作文件。"""
        exp = list_sandbox_files("exports", base_dir=sandbox_root)
        ws = list_sandbox_files("workspace", base_dir=sandbox_root)
        return json.dumps({"exports": exp, "workspace": ws}, ensure_ascii=False)

    @tool
    def crawl_amazon_product_reviews(url_or_asin: str, site: str = "", max_reviews: int = 25) -> str:
        """
        快速公开页预览抓取（Playwright 无头模式，仅抓公开详情页约 8~25 条精选评论并入库）。
        注意：如果用户明确要求「采集所有评论 / 深度采集 / 尽量多抓评论」，请优先调用 `dispatch_chrome_deep_crawl` 联动本机 Chrome MV3 扩展执行多星级 5 层切片深度采集！
        """
        res = crawl_and_ingest_amazon_reviews(
            url_or_asin=url_or_asin,
            site=site,
            max_reviews=max(5, min(int(max_reviews), 50)),
            db_path=db_path,
            scheduler=scheduler,
        )
        return json.dumps(res, ensure_ascii=False)

    @tool
    def dispatch_chrome_deep_crawl(
        url_or_asin: str,
        site: str = "",
        keywords: str = "",
        max_pages_per_slice: int = 10,
    ) -> str:
        """
        向本机 Chrome MV3 采集扩展下发「子变体拆分 + 多星级 5 层切片深度采集」任务（当用户要求爬取全部评论/深度采集时必须优先调用此工具！）。
        重要提示：调用本工具时，请根据商品品类与目标站点语种，在 `keywords` 参数中传入 8~15 个逗号分隔的高频品类词（例如德站保温杯传 "kalt,eis,strohhalm,deckel,dicht,farbe,schwer,auto,wasser,größe"），能大幅提高 5 星/4 星文字评论覆盖率！
        注意：下发成功后严禁再调用通用 playwright MCP（browser_navigate）打开空白浏览器。
        """
        try:
            asin, detected_site, domain = parse_amazon_url_or_asin(url_or_asin, default_site=site or "DE")
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

        kw_list = [k.strip() for k in keywords.replace("，", ",").split(",") if k.strip()] if keywords else []
        task = create_crawl_task(
            asin=asin,
            site=detected_site,
            origin=f"https://www.{domain}",
            keywords=kw_list,
            max_pages_per_slice=max(1, min(10, int(max_pages_per_slice or 10))),
            db_path=db_path,
        )
        bridge = ensure_chrome_bridge_started(db_path=db_path) if db_path == DEFAULT_DB_PATH else {"ok": True, "mode": "test_db"}
        return json.dumps(
            {
                "ok": True,
                "task": task,
                "bridge": bridge,
                "next_step": (
                    f"已将 {asin}（{detected_site}）深度采集任务 {task['task_id']} 写入本地任务队列（8015 端口）。"
                    "【严禁调用 playwright MCP / browser_navigate 打开无 Cookie 空白浏览器！】"
                    "请保持本机已登录 Amazon 的 Chrome 打开并加载 v1.4.0 扩展（将自动认领、自动探测子变体 ASIN、按品类词切片并边采边回传入库）；"
                    f"请调用 check_crawl_task_status('{task['task_id']}') 跟进实时进度。"
                ),
            },
            ensure_ascii=False,
        )

    @tool
    def check_crawl_task_status(task_id: str = "") -> str:
        """查询 Chrome MV3 深度采集任务的实时状态、切片进度、已采集去重条数，以及该 ASIN 当前在 SQLite 中的最新入库数量。"""
        if task_id.strip():
            task = get_crawl_task(task_id.strip(), db_path=db_path)
            if not task:
                return json.dumps({"ok": False, "error": f"未找到任务 {task_id}"}, ensure_ascii=False)
            ins = compute_stratified_insights(task["asin"], db_path=db_path)
            return json.dumps(
                {
                    "ok": True,
                    "task": task,
                    "db_total_analyzed": ins.get("total_analyzed", 0) if ins.get("exists") else 0,
                    "avg_stars_corrected": ins.get("avg_stars_corrected", 0) if ins.get("exists") else 0,
                },
                ensure_ascii=False,
            )
        tasks = list_crawl_tasks(limit=8, db_path=db_path)
        return json.dumps({"ok": True, "count": len(tasks), "tasks": tasks}, ensure_ascii=False)

    return [
        dispatch_chrome_deep_crawl,
        check_crawl_task_status,
        crawl_amazon_product_reviews,
        list_amazon_products,
        get_stratified_review_insights,
        search_amazon_reviews,
        export_amazon_report,
        check_rate_limit_pool,
        inspect_fallback_scheduler_plan,
        list_sandbox_reports,
    ]
