"""
Amazon 评论双引擎洞察插件注册入口（供 Harness 底座动态发现挂载）。
"""

from __future__ import annotations

import os
import re
import webbrowser
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from harness_core.registry import PROJECT_ROOT, PluginSpec, SkillMetadata
from plugins.amazon_review.analyzer import compute_stratified_insights, run_incremental_extraction
from plugins.amazon_review.db import (
    DEFAULT_DB_PATH,
    claim_next_crawl_task,
    complete_crawl_task,
    create_crawl_task,
    get_crawl_task,
    ingest_reviews_batch,
    list_crawl_tasks,
    list_products,
    query_reviews,
    update_crawl_task_progress,
)
from plugins.amazon_review.exporter import EXPORT_DIR, export_insight_bundle
from plugins.amazon_review.fallback_scheduler import FallbackScheduler
from plugins.amazon_review.playwright_crawler import crawl_and_ingest_amazon_reviews, parse_amazon_url_or_asin
from plugins.amazon_review.rate_limit_scheduler import get_scheduler_status, report_rate_limit
from plugins.amazon_review.tools import _write_markdown_report, build_amazon_review_tools


class CrawlRequest(BaseModel):
    url_or_asin: str
    site: str = ""
    max_reviews: int = 25


class ChromeIngestPayload(BaseModel):
    asin: str
    site: str = "DE"
    title: str = ""
    total_ratings: int = 0
    star_distribution: dict[str, Any] | None = None
    category_schema: str = "general"
    reviews: list[dict[str, Any]] = []


class RateLimitReportPayload(BaseModel):
    profile_id: str = "profile_a"
    reason: str = "HTTP 429 / Login Wall"


class CreateCrawlTaskPayload(BaseModel):
    url_or_asin: str
    site: str = ""
    keywords: list[str] = []
    max_pages_per_slice: int = 10


class CrawlTaskProgressPayload(BaseModel):
    collected_count: int = 0
    slice_index: int = 0
    total_slices: int = 0
    status_text: str = ""
    last_error: str = ""


class CrawlTaskCompletePayload(BaseModel):
    status: str = "completed"
    collected_count: int = 0
    slice_index: int = 0
    total_slices: int = 0
    status_text: str = ""
    last_error: str = ""


def _make_offline_fallback(db_path: str):
    """离线/无 API Key/local-rule 时的确定性兜底摘要（绝不编造数字）。"""

    def _fallback(message: str) -> dict[str, Any] | None:
        products = list_products(db_path=db_path)
        m = re.search(r"\b(B0[A-Z0-9]{8})\b", message.upper())
        target_asin = m.group(1) if m else (products[0]["asin"] if products else None)
        trace: list[dict[str, Any]] = []

        if "限流" in message or "冷却" in message or "429" in message:
            st = get_scheduler_status(db_path=db_path)
            trace.append({"tool": "check_rate_limit_pool", "args": {}, "result_summary": f"可用 {st['active_profiles']}/{st['total_profiles']}"})
            return {
                "reply": f"【离线确定性模式】防限流调度池当前健康槽位：**{st['active_profiles']}/{st['total_profiles']}**，历史轮换 **{len(st['recent_rotations'])}** 次。",
                "tool_trace": trace,
            }

        if target_asin:
            ins = compute_stratified_insights(target_asin, db_path=db_path)
            if ins.get("exists") and ins.get("total_analyzed", 0) > 0:
                trace.append(
                    {
                        "tool": "get_stratified_review_insights",
                        "args": {"asin": target_asin},
                        "result_summary": f"分析 {ins['total_analyzed']} 条，纠偏均星 {ins['avg_stars_corrected']}★",
                    }
                )
                top_neg = ", ".join(
                    f"{x['label']}({x['count']}条/{x['pct_of_negative']}%)"
                    for x in ins["negative_focus_breakdown"][:3]
                ) or "暂无显著集中痛点"
                return {
                    "reply": (
                        f"【离线确定性模式】竞品 `{ins['asin']}`（{ins['title']}）："
                        f"共分析 **{ins['total_analyzed']}** 条评论，原始均星 `{ins['avg_stars_raw']}★` → "
                        f"分层加权纠偏均星 **`{ins['avg_stars_corrected']}★`**，"
                        f"1-2 星差评 **{ins['negative_count']}** 条，核心差评痛点：{top_neg}。"
                    ),
                    "tool_trace": trace,
                }

        trace.append({"tool": "list_amazon_products", "args": {}, "result_summary": f"共 {len(products)} 个商品"})
        return {
            "reply": f"【离线确定性模式】本地已入库 **{len(products)}** 个 Amazon 竞品。",
            "tool_trace": trace,
        }

    return _fallback


def register_plugin(context: dict[str, Any], skill_meta: SkillMetadata) -> PluginSpec:
    sandbox_root = context.get("sandbox_root", PROJECT_ROOT)
    db_path = context.get("amazon_db_path", DEFAULT_DB_PATH)
    export_dir = context.get("export_dir", os.path.join(sandbox_root, "exports"))
    get_current_user = context.get("get_current_user")

    fallback_scheduler = FallbackScheduler()
    tools = build_amazon_review_tools(
        db_path=db_path,
        export_dir=export_dir,
        sandbox_root=sandbox_root,
        fallback_scheduler=fallback_scheduler,
    )

    root_router = APIRouter(tags=["plugin:amazon-review"])
    router = APIRouter(prefix="/api/plugins/amazon-review", tags=["plugin:amazon-review"])
    deps = [Depends(get_current_user)] if callable(get_current_user) else []

    # 兼容现有 Chrome MV3 插件零配置一键回传接口（默认指向 http://127.0.0.1:8015/api/ingest）
    @root_router.post("/api/ingest")
    def api_chrome_ingest(payload: ChromeIngestPayload):
        if not payload.reviews:
            raise HTTPException(status_code=400, detail="reviews 不能为空")
        res = ingest_reviews_batch(
            asin=payload.asin,
            reviews=payload.reviews,
            site=payload.site,
            title=payload.title,
            total_ratings=payload.total_ratings,
            star_distribution=payload.star_distribution,
            category_schema=payload.category_schema,
            db_path=db_path,
        )
        run_incremental_extraction(asin=payload.asin, schema_name=payload.category_schema, db_path=db_path)
        return res

    @root_router.post("/api/scheduler/report-limit")
    def api_chrome_report_limit(payload: RateLimitReportPayload):
        return report_rate_limit(profile_id=payload.profile_id, reason=payload.reason, db_path=db_path)

    # ===== Chrome MV3 <-> Harness/LAOWU AGI 本地深度采集任务队列接口（8015 端口零配置互通） =====
    @root_router.post("/api/crawl-tasks")
    def api_create_crawl_task(payload: CreateCrawlTaskPayload):
        try:
            asin, site, domain = parse_amazon_url_or_asin(payload.url_or_asin, default_site=payload.site or "DE")
            task = create_crawl_task(
                asin=asin,
                site=site,
                origin=f"https://www.{domain}",
                keywords=payload.keywords,
                max_pages_per_slice=payload.max_pages_per_slice,
                db_path=db_path,
            )
            return {"ok": True, "task": task}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @root_router.get("/api/crawl-tasks")
    def api_list_crawl_tasks(limit: int = 10):
        return {"ok": True, "tasks": list_crawl_tasks(limit=limit, db_path=db_path)}

    @root_router.get("/api/crawl-tasks/next")
    def api_claim_next_crawl_task():
        task = claim_next_crawl_task(db_path=db_path)
        return {"ok": True, "task": task}

    @root_router.get("/api/crawl-tasks/{task_id}")
    def api_get_crawl_task(task_id: str):
        task = get_crawl_task(task_id=task_id, db_path=db_path)
        if not task:
            raise HTTPException(status_code=404, detail=f"未找到任务 {task_id}")
        return {"ok": True, "task": task}

    @root_router.post("/api/crawl-tasks/{task_id}/progress")
    def api_update_crawl_task_progress(task_id: str, payload: CrawlTaskProgressPayload):
        task = update_crawl_task_progress(
            task_id=task_id,
            collected_count=payload.collected_count,
            slice_index=payload.slice_index,
            total_slices=payload.total_slices,
            status_text=payload.status_text,
            last_error=payload.last_error,
            db_path=db_path,
        )
        if not task:
            raise HTTPException(status_code=404, detail=f"未找到任务 {task_id}")
        return {"ok": True, "task": task}

    @root_router.post("/api/crawl-tasks/{task_id}/complete")
    def api_complete_crawl_task(task_id: str, payload: CrawlTaskCompletePayload):
        task = complete_crawl_task(
            task_id=task_id,
            status=payload.status,
            collected_count=payload.collected_count,
            slice_index=payload.slice_index,
            total_slices=payload.total_slices,
            status_text=payload.status_text,
            last_error=payload.last_error,
            db_path=db_path,
        )
        if not task:
            raise HTTPException(status_code=404, detail=f"未找到任务 {task_id}")
        return {"ok": True, "task": task}

    @router.post("/open-in-chrome", dependencies=deps)
    def api_open_in_chrome(payload: CrawlRequest):
        try:
            asin, site, domain = parse_amazon_url_or_asin(payload.url_or_asin, default_site=payload.site or "DE")
            target_url = f"https://www.{domain}/dp/{asin}"
            webbrowser.open(target_url)
            return {"ok": True, "asin": asin, "site": site, "url": target_url}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/products", dependencies=deps)
    def api_products():
        return {"products": list_products(db_path=db_path)}

    @router.get("/insights/{asin}", dependencies=deps)
    def api_insights(asin: str):
        ins = compute_stratified_insights(asin.strip().upper(), db_path=db_path)
        if not ins.get("exists"):
            raise HTTPException(status_code=404, detail=f"未找到 ASIN {asin}")
        return ins

    @router.get("/reviews/{asin}", dependencies=deps)
    def api_reviews(asin: str, only_negative: bool = False, page: int = 1, page_size: int = 20):
        return query_reviews(
            asin=asin.strip().upper(),
            only_negative=only_negative,
            page=page,
            page_size=page_size,
            db_path=db_path,
        )

    @router.post("/export/{asin}", dependencies=deps)
    def api_export(asin: str):
        target = asin.strip().upper()
        try:
            bundle = export_insight_bundle(target, db_path=db_path, export_dir=export_dir)
            ins = compute_stratified_insights(target, db_path=db_path)
            md_name = _write_markdown_report(ins, export_dir=export_dir)
            return {
                "ok": True,
                "asin": target,
                "excel_filename": bundle["excel_filename"],
                "html_filename": bundle["html_filename"],
                "markdown_filename": md_name,
            }
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/crawl", dependencies=deps)
    def api_crawl(payload: CrawlRequest):
        try:
            return crawl_and_ingest_amazon_reviews(
                url_or_asin=payload.url_or_asin,
                site=payload.site,
                max_reviews=payload.max_reviews,
                db_path=db_path,
                scheduler=fallback_scheduler,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/fallback-scheduler/status", dependencies=deps)
    def api_fallback_status():
        return fallback_scheduler.get_status_snapshot()

    root_router.include_router(router)

    return PluginSpec(
        plugin_id=skill_meta.skill_id,
        name=skill_meta.name,
        description=skill_meta.description,
        skill=skill_meta,
        tools=tools,
        router=root_router,
        fallback_handler=_make_offline_fallback(db_path),
        status="active",
    )
