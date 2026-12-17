"""
真实 Playwright 三级防风控 Amazon 评论抓取与自动入库引擎。

功能闭环：
1. 自动解析任意 Amazon 链接或裸 ASIN，识别站点（DE/US/UK/FR/IT/ES/JP）与域名；
2. 复用本机 Edge / Chrome（channel="msedge" / "chrome"）执行 FallbackScheduler 三级降级：
   - L1_DIRECT: 直连 /product-reviews/{asin}/ 评论页
   - L2_PUBLIC_ROTATED: 命中登录墙/429/验证码时无缝切换公开商品页 /dp/{asin}（带本地语言与随机桌面 UA）
   - L3_HUMAN_PACED: 拟人滚动 + 慢速等待兜底
3. 兼容 Amazon 2026 驼峰 DOM（reviewText / reviewTitle）、#arp-root 与经典结构，过滤 Rufus "Chat history"；
4. 抓完自动调用 ingest_reviews_batch 幂等入库 + run_incremental_extraction 增量抽取，返回完整纠偏洞察与降级轨迹。
"""

from __future__ import annotations

import random
import re
import time
from typing import Any

from plugins.amazon_review.analyzer import compute_stratified_insights, run_incremental_extraction
from plugins.amazon_review.db import DEFAULT_DB_PATH, ingest_reviews_batch
from plugins.amazon_review.fallback_scheduler import (
    CrawlTier,
    FallbackScheduler,
    parse_amazon_public_reviews_html,
)

DOMAIN_TO_SITE: dict[str, str] = {
    "amazon.de": "DE",
    "amazon.com": "US",
    "amazon.co.uk": "UK",
    "amazon.fr": "FR",
    "amazon.it": "IT",
    "amazon.es": "ES",
    "amazon.co.jp": "JP",
}

SITE_TO_DOMAIN: dict[str, str] = {v: k for k, v in DOMAIN_TO_SITE.items()}

SITE_LOCALES: dict[str, str] = {
    "DE": "de-DE",
    "US": "en-US",
    "UK": "en-GB",
    "FR": "fr-FR",
    "IT": "it-IT",
    "ES": "es-ES",
    "JP": "ja-JP",
}

USER_AGENTS: tuple[str, ...] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36 Edg/133.0.0.0",
)


def parse_amazon_url_or_asin(url_or_asin: str, default_site: str = "DE") -> tuple[str, str, str]:
    """从任意 Amazon 链接或裸 ASIN 中提取 (asin, site, domain)。"""
    text = (url_or_asin or "").strip()
    asin_m = re.search(r"(?:/dp/|/gp/product/|/product-reviews/|\b)(B0[A-Z0-9]{8})\b", text.upper())
    if not asin_m:
        raise ValueError(f"无法从输入中识别有效的 Amazon ASIN（形如 B0XXXXXXXX）：{url_or_asin}")
    asin = asin_m.group(1)

    site = (default_site or "DE").strip().upper()
    low = text.lower()
    for dom, st in DOMAIN_TO_SITE.items():
        if dom in low:
            site = st
            break
    domain = SITE_TO_DOMAIN.get(site, "amazon.de")
    return asin, site, domain


def _launch_browser(p):
    for ch in ("msedge", "chrome"):
        try:
            return p.chromium.launch(channel=ch, headless=True)
        except Exception:
            continue
    return p.chromium.launch(headless=True)


def _extract_dom_payload_in_page(page, max_reviews: int = 30) -> dict[str, Any]:
    """在真实渲染后的 DOM 中提取商品标题、评分分布与评论列表（兼容 2026 驼峰 DOM 与经典结构）。"""
    return page.evaluate(
        """(maxReviews) => {
            const pickText = (el) => el ? (el.innerText || el.textContent || "").replace(/\\s+/g, " ").trim() : "";

            // 1. 商品标题（严格避开 Rufus 左侧隐藏标题 Chat history）
            let title = "";
            for (const sel of ["#productTitle", "a[data-hook='product-link']", "h1#title"]) {
                const el = document.querySelector(sel);
                const t = pickText(el);
                if (t && t.toLowerCase() !== "chat history") { title = t; break; }
            }

            // 2. 总评分数
            let totalRatings = 0;
            const ratingEl = document.querySelector("#acrCustomerReviewText, [data-hook='total-review-count'], [data-hook='cr-filter-info-review-rating-count']");
            if (ratingEl) {
                const m = pickText(ratingEl).replace(/[.,\\s]/g, "").match(/(\\d+)/);
                if (m) totalRatings = parseInt(m[1], 10);
            }

            // 3. 星级分布
            const starDist = {};
            document.querySelectorAll("#histogramTable tr, ul[aria-label] li").forEach(row => {
                const txt = pickText(row);
                const sm = txt.match(/([1-5])\\s*(?:star|Stern|étoile|stelle|estrella|星)/i);
                const pm = txt.match(/(\\d{1,3})\\s*%/);
                if (sm && pm) starDist[sm[1]] = parseInt(pm[1], 10);
            });

            // 4. 评论条目（同时兼容 #arp-root、2026 驼峰 DOM、经典 data-hook="review"）
            const nodes = Array.from(document.querySelectorAll(
                "article.arp-review[data-review-id], div[data-hook='review'], li[data-hook='review']"
            ));
            const reviews = [];
            const seen = new Set();

            for (const node of nodes) {
                if (reviews.length >= maxReviews) break;
                const rid = node.getAttribute("data-review-id") || node.id || ("RDOM" + reviews.length);
                if (seen.has(rid)) continue;

                const titleEl = node.querySelector("[data-hook='reviewTitle'], [data-hook='review-title'], a.review-title");
                const bodyEl = node.querySelector("[data-hook='reviewText'], [data-hook='review-body'], span.review-text-content");
                const starEl = node.querySelector("[data-hook='review-star-rating'], [data-hook='cmps-review-star-rating'], i.review-rating");
                const authorEl = node.querySelector(".a-profile-name");
                const dateEl = node.querySelector("[data-hook='review-date']");
                const varEl = node.querySelector("[data-hook='format-strip'], [data-hook='format-strip-linkless']");
                const vpEl = node.querySelector("[data-hook='avp-badge'], [data-hook='avp-badge-linkless']");

                let rTitle = pickText(titleEl);
                if (rTitle.toLowerCase() === "chat history") rTitle = "";
                const rBody = pickText(bodyEl);
                if (!rBody) continue;

                let stars = 5;
                const starTxt = pickText(starEl);
                const stM = starTxt.match(/([1-5])(?:[.,]0)?/);
                if (stM) stars = parseInt(stM[1], 10);

                seen.add(rid);
                reviews.push({
                    review_id: rid,
                    stars,
                    title: rTitle,
                    body: rBody,
                    author: pickText(authorEl),
                    review_date: pickText(dateEl),
                    variant: pickText(varEl) || "Default",
                    verified_purchase: vpEl ? 1 : 0,
                    helpful_votes: 0,
                });
            }

            return { title, totalRatings, starDist, reviews };
        }""",
        max_reviews,
    )


def crawl_and_ingest_amazon_reviews(
    url_or_asin: str,
    site: str = "",
    max_reviews: int = 25,
    db_path: str = DEFAULT_DB_PATH,
    scheduler: FallbackScheduler | None = None,
) -> dict[str, Any]:
    """
    真实执行 Playwright 三级防风控降级爬取并自动幂等入库与分层纠偏分析。
    """
    asin, detected_site, domain = parse_amazon_url_or_asin(url_or_asin, default_site=site or "DE")
    sched = scheduler or FallbackScheduler()
    locale = SITE_LOCALES.get(detected_site, "en-US")

    from playwright.sync_api import sync_playwright

    captured_meta: dict[str, Any] = {"title": "", "total_ratings": 0, "star_distribution": {}}

    def _run_browser_fetch(target_url: str, human_pace: bool = False) -> dict[str, Any]:
        with sync_playwright() as p:
            browser = _launch_browser(p)
            context = browser.new_context(
                user_agent=random.choice(USER_AGENTS),
                locale=locale,
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()
            try:
                resp = page.goto(target_url, wait_until="domcontentloaded", timeout=22000)
                status = resp.status if resp else 200
                if human_pace:
                    time.sleep(random.uniform(1.2, 2.2))
                    page.mouse.wheel(0, 900)
                    time.sleep(random.uniform(0.8, 1.5))
                    page.mouse.wheel(0, 1200)
                    time.sleep(random.uniform(0.8, 1.4))
                else:
                    time.sleep(1.2)
                    page.mouse.wheel(0, 1400)
                    time.sleep(0.8)

                final_url = page.url
                html = page.content()
                dom_data = _extract_dom_payload_in_page(page, max_reviews=max_reviews)
                reviews = dom_data.get("reviews") or parse_amazon_public_reviews_html(html)
                if dom_data.get("title"):
                    captured_meta["title"] = dom_data["title"]
                if dom_data.get("totalRatings"):
                    captured_meta["total_ratings"] = dom_data["totalRatings"]
                if dom_data.get("starDist"):
                    captured_meta["star_distribution"] = dom_data["starDist"]

                return {
                    "status_code": status,
                    "final_url": final_url,
                    "html": html,
                    "reviews": reviews,
                }
            finally:
                context.close()
                browser.close()

    executors = {
        CrawlTier.L1_DIRECT: lambda a, s, pc: _run_browser_fetch(
            f"https://www.{domain}/product-reviews/{a}/ref=cm_cr_dp_d_show_all_btm?ie=UTF8&reviewerType=all_reviews",
            human_pace=False,
        ),
        CrawlTier.L2_PUBLIC_ROTATED: lambda a, s, pc: _run_browser_fetch(
            f"https://www.{domain}/dp/{a}",
            human_pace=False,
        ),
        CrawlTier.L3_HUMAN_PACED: lambda a, s, pc: _run_browser_fetch(
            f"https://www.{domain}/dp/{a}#customerReviews",
            human_pace=True,
        ),
    }

    run_res = sched.execute_with_fallback(asin=asin, site=detected_site, executors=executors)

    if not run_res.ok:
        return {
            "ok": False,
            "asin": asin,
            "site": detected_site,
            "aborted_reason": run_res.aborted_reason,
            "elapsed_sec": run_res.elapsed_sec,
            "fallback_events": run_res.events,
            "hint": "目标站点触发登录墙/验证码或全部策略冷却，建议使用配套 Chrome MV3 插件复用登录态深度采集。",
        }

    # 如果抓到评论，自动幂等入库 + 增量抽取 + 分层纠偏
    ingest_summary = {}
    insights_summary = {}
    if run_res.reviews:
        for r in run_res.reviews:
            r.setdefault("source_slice", f"playwright_{run_res.used_tier}")
        ingest_summary = ingest_reviews_batch(
            asin=asin,
            reviews=run_res.reviews,
            site=detected_site,
            title=captured_meta["title"] or f"Amazon {detected_site} {asin}",
            total_ratings=captured_meta["total_ratings"],
            star_distribution=captured_meta["star_distribution"] or None,
            db_path=db_path,
        )
        run_incremental_extraction(asin=asin, schema_name="general", db_path=db_path)
        ins = compute_stratified_insights(asin=asin, db_path=db_path)
        if ins.get("exists"):
            insights_summary = {
                "total_analyzed": ins["total_analyzed"],
                "avg_stars_raw": ins["avg_stars_raw"],
                "avg_stars_corrected": ins["avg_stars_corrected"],
                "negative_count": ins["negative_count"],
                "top_focus": ins["by_key_focus"][:5],
            }

    return {
        "ok": True,
        "asin": asin,
        "site": detected_site,
        "domain": domain,
        "title": captured_meta["title"],
        "used_tier": run_res.used_tier,
        "elapsed_sec": run_res.elapsed_sec,
        "captured_count": len(run_res.reviews),
        "fallback_events": run_res.events,
        "ingest_summary": ingest_summary,
        "insights_summary": insights_summary,
        "note": (
            "公开页采集完成并已自动入库。"
            if run_res.reviews
            else "页面访问成功但当前站点公开页未返回可见文字评论（可能受非本地邮编或登录态限制），可配合 Chrome MV3 插件补采全量评论。"
        ),
    }
