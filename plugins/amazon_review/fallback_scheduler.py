"""
Playwright 三级防风控自动降级与冷却调度引擎（FallbackScheduler）。

核心设计（100% 对齐生产采集防风控闭环）：
1. 三级采集策略：
   - L1_DIRECT: 直连评论页（最快，默认首选）
   - L2_PUBLIC_ROTATED: 换身份/UA/本地邮编切换至公开商品页与评论切片（命中登录墙/429 时无缝降级）
   - L3_HUMAN_PACED: 拟人化随机滚动、停顿与低频重试（高风控站点兜底）
2. 6 类风控信号自动识别：
   - rate_limit_429 / service_503 / login_wall / captcha / empty_shell / timeout
3. 指数退避冷却与动态排序：
   - 冷却阶梯：180s → 360s → 600s（按连续命中次数升级）
   - 每次调度按「未冷却 > 历史成功率 > 策略优先级」动态排序，全冷却时安全熔断不死循环
4. 生产排坑适配：
   - 兼容 Amazon 2026 公开页驼峰 DOM（reviewText / reviewTitle）与新版 #arp-root；
   - 欧洲站（DE/FR/IT/ES/UK）自动附带本地默认邮编映射，避免非本地收货地址折叠评论；
   - 过滤 Rufus 隐藏标题 "Chat history"。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Callable


class RiskSignal(str, Enum):
    OK = "ok"
    RATE_LIMIT_429 = "rate_limit_429"
    SERVICE_503 = "service_503"
    LOGIN_WALL = "login_wall"
    CAPTCHA = "captcha"
    EMPTY_SHELL = "empty_shell"
    TIMEOUT = "timeout"


class CrawlTier(str, Enum):
    L1_DIRECT = "L1_DIRECT"
    L2_PUBLIC_ROTATED = "L2_PUBLIC_ROTATED"
    L3_HUMAN_PACED = "L3_HUMAN_PACED"


COOLDOWN_LADDER_SECONDS: tuple[int, ...] = (180, 360, 600)

SITE_LOCAL_POSTAL_CODES: dict[str, str] = {
    "DE": "10115",
    "FR": "75001",
    "UK": "SW1A 1AA",
    "IT": "00118",
    "ES": "28001",
    "US": "10001",
    "JP": "100-0001",
}


def classify_risk_signal(
    status_code: int | None = None,
    html: str = "",
    final_url: str = "",
    error: Exception | None = None,
) -> RiskSignal:
    """识别 6 类 Amazon 防风控拦截信号。"""
    if error is not None:
        err_msg = f"{type(error).__name__}: {error}".lower()
        if "timeout" in err_msg or "timed out" in err_msg:
            return RiskSignal.TIMEOUT

    if status_code == 429:
        return RiskSignal.RATE_LIMIT_429
    if status_code == 503:
        return RiskSignal.SERVICE_503

    low_url = (final_url or "").lower()
    low_html = (html or "").lower()

    if "/ap/signin" in low_url or "ap_email" in low_html or "sign-in" in low_url:
        return RiskSignal.LOGIN_WALL

    if (
        "validatecaptcha" in low_html
        or "enter the characters you see below" in low_html
        or "robot check" in low_html
        or "opfcaptcha" in low_html
    ):
        return RiskSignal.CAPTCHA

    if status_code == 200 and len(low_html.strip()) < 200:
        return RiskSignal.EMPTY_SHELL

    return RiskSignal.OK


def parse_amazon_public_reviews_html(html: str) -> list[dict[str, Any]]:
    """
    确定性解析 Amazon 2026 公开页驼峰 DOM（reviewText / reviewTitle）与经典 review-body 结构。
    自动过滤 Rufus 隐藏标题 'Chat history'。
    """
    reviews: list[dict[str, Any]] = []
    # 兼容 article.arp-review[data-review-id] 与 div[data-hook="review"]
    block_pattern = re.compile(
        r'<(?:div|article)[^>]*(?:id="(R[A-Z0-9]{8,})"|data-review-id="(R[A-Z0-9]{8,})")[^>]*>(.*?)</(?:div|article)>',
        flags=re.IGNORECASE | re.DOTALL,
    )

    for m in block_pattern.finditer(html or ""):
        review_id = m.group(1) or m.group(2)
        block = m.group(3)

        # 兼容 2026 驼峰 data-hook="reviewTitle" 与经典 data-hook="review-title"
        title_m = re.search(
            r'data-hook="(?:reviewTitle|review-title)"[^>]*>(.*?)</(?:a|span|div)>',
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        # 兼容 2026 驼峰 data-hook="reviewText" 与经典 data-hook="review-body"
        body_m = re.search(
            r'data-hook="(?:reviewText|review-body)"[^>]*>(.*?)</(?:span|div|p)>',
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        star_m = re.search(r"([1-5])(?:[.,]0)?\s*(?:out of 5|von 5|sur 5|星)", block, flags=re.IGNORECASE)

        raw_title = re.sub(r"<[^>]+>", " ", title_m.group(1)).strip() if title_m else ""
        raw_body = re.sub(r"<[^>]+>", " ", body_m.group(1)).strip() if body_m else ""
        clean_title = re.sub(r"\s+", " ", raw_title)
        clean_body = re.sub(r"\s+", " ", raw_body)

        if clean_title.lower() == "chat history":
            clean_title = ""
        if not clean_body:
            continue

        reviews.append(
            {
                "review_id": review_id,
                "stars": int(star_m.group(1)) if star_m else 5,
                "title": clean_title,
                "body": clean_body,
            }
        )
    return reviews


@dataclass
class TierState:
    tier: CrawlTier
    base_priority: int
    success_count: int = 0
    failure_count: int = 0
    consecutive_failures: int = 0
    cooldown_until: datetime | None = None
    last_signal: RiskSignal = RiskSignal.OK

    @property
    def success_rate(self) -> float:
        total = self.success_count + self.failure_count
        return 1.0 if total == 0 else self.success_count / total

    def is_in_cooldown(self, now: datetime) -> bool:
        return self.cooldown_until is not None and self.cooldown_until > now


@dataclass
class FallbackRunResult:
    ok: bool
    asin: str
    site: str
    used_tier: str | None
    reviews: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    elapsed_sec: float = 0.0
    aborted_reason: str = ""


class FallbackScheduler:
    """三级防风控降级与指数退避冷却调度器。"""

    def __init__(
        self,
        cooldown_ladder: tuple[int, ...] = COOLDOWN_LADDER_SECONDS,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.cooldown_ladder = cooldown_ladder
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.tiers: dict[CrawlTier, TierState] = {
            CrawlTier.L1_DIRECT: TierState(tier=CrawlTier.L1_DIRECT, base_priority=1),
            CrawlTier.L2_PUBLIC_ROTATED: TierState(tier=CrawlTier.L2_PUBLIC_ROTATED, base_priority=2),
            CrawlTier.L3_HUMAN_PACED: TierState(tier=CrawlTier.L3_HUMAN_PACED, base_priority=3),
        }

    def get_ranked_available_tiers(self) -> list[TierState]:
        """动态排序：仅返回未处于冷却期的策略，按(成功率降序, 优先级升序)排序。"""
        now = self._clock()
        available = [st for st in self.tiers.values() if not st.is_in_cooldown(now)]
        available.sort(key=lambda st: (-st.success_rate, st.base_priority))
        return available

    def record_failure(self, tier: CrawlTier, signal: RiskSignal) -> int:
        st = self.tiers[tier]
        st.failure_count += 1
        st.consecutive_failures += 1
        st.last_signal = signal
        idx = min(st.consecutive_failures - 1, len(self.cooldown_ladder) - 1)
        cooldown_sec = self.cooldown_ladder[idx]
        st.cooldown_until = self._clock() + timedelta(seconds=cooldown_sec)
        return cooldown_sec

    def record_success(self, tier: CrawlTier) -> None:
        st = self.tiers[tier]
        st.success_count += 1
        st.consecutive_failures = 0
        st.last_signal = RiskSignal.OK
        st.cooldown_until = None

    def get_status_snapshot(self) -> dict[str, Any]:
        now = self._clock()
        tiers_out = []
        for st in self.tiers.values():
            remaining = 0
            if st.cooldown_until and st.cooldown_until > now:
                remaining = int((st.cooldown_until - now).total_seconds())
            tiers_out.append(
                {
                    "tier": st.tier.value,
                    "base_priority": st.base_priority,
                    "success_count": st.success_count,
                    "failure_count": st.failure_count,
                    "consecutive_failures": st.consecutive_failures,
                    "success_rate": round(st.success_rate, 3),
                    "in_cooldown": remaining > 0,
                    "cooldown_remaining_sec": remaining,
                    "last_signal": st.last_signal.value,
                }
            )
        return {
            "cooldown_ladder_sec": list(self.cooldown_ladder),
            "available_tiers": [t.tier.value for t in self.get_ranked_available_tiers()],
            "tiers": tiers_out,
        }

    def execute_with_fallback(
        self,
        asin: str,
        site: str,
        executors: dict[CrawlTier, Callable[[str, str, str], dict[str, Any]]],
    ) -> FallbackRunResult:
        """
        按动态排序依次尝试各可用策略：
        - 命中 6 类风控信号时触发指数退避冷却，并自动无缝降级到下一可用策略；
        - 若全部策略均在冷却期，触发全局安全熔断。
        """
        t0 = time.perf_counter()
        postal_code = SITE_LOCAL_POSTAL_CODES.get(site.upper(), "10001")
        events: list[dict[str, Any]] = []

        ranked = self.get_ranked_available_tiers()
        if not ranked:
            return FallbackRunResult(
                ok=False,
                asin=asin,
                site=site,
                used_tier=None,
                events=events,
                elapsed_sec=round(time.perf_counter() - t0, 3),
                aborted_reason="ALL_TIERS_IN_COOLDOWN",
            )

        for st in ranked:
            fn = executors.get(st.tier)
            if fn is None:
                continue
            try:
                resp = fn(asin, site.upper(), postal_code)
                signal = classify_risk_signal(
                    status_code=resp.get("status_code", 200),
                    html=resp.get("html", ""),
                    final_url=resp.get("final_url", ""),
                )
                if signal != RiskSignal.OK:
                    cd = self.record_failure(st.tier, signal)
                    events.append(
                        {
                            "tier": st.tier.value,
                            "outcome": "fallback_triggered",
                            "signal": signal.value,
                            "cooldown_sec": cd,
                            "postal_code": postal_code,
                        }
                    )
                    continue

                reviews = resp.get("reviews")
                if reviews is None:
                    reviews = parse_amazon_public_reviews_html(resp.get("html", ""))

                self.record_success(st.tier)
                events.append(
                    {
                        "tier": st.tier.value,
                        "outcome": "success",
                        "signal": RiskSignal.OK.value,
                        "captured_count": len(reviews),
                        "postal_code": postal_code,
                    }
                )
                return FallbackRunResult(
                    ok=True,
                    asin=asin,
                    site=site.upper(),
                    used_tier=st.tier.value,
                    reviews=reviews,
                    events=events,
                    elapsed_sec=round(time.perf_counter() - t0, 3),
                )
            except Exception as exc:
                signal = classify_risk_signal(error=exc)
                if signal == RiskSignal.OK:
                    signal = RiskSignal.EMPTY_SHELL
                cd = self.record_failure(st.tier, signal)
                events.append(
                    {
                        "tier": st.tier.value,
                        "outcome": "exception_fallback",
                        "signal": signal.value,
                        "error": str(exc),
                        "cooldown_sec": cd,
                    }
                )

        return FallbackRunResult(
            ok=False,
            asin=asin,
            site=site.upper(),
            used_tier=None,
            events=events,
            elapsed_sec=round(time.perf_counter() - t0, 3),
            aborted_reason="ALL_ATTEMPTED_TIERS_FAILED",
        )
