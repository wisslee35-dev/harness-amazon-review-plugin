"""
LangChain Deep Agents 自主工具编排 + Playwright 三级防风控降级 7 项自动化单测。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from typing import Any

from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage

from harness_core.agent_engine import run_harness_chat
from harness_core.config import update_harness_config
from harness_core.registry import PluginRegistry
from plugins.amazon_review.analyzer import run_incremental_extraction
from plugins.amazon_review.db import ingest_reviews_batch
from plugins.amazon_review.fallback_scheduler import (
    CrawlTier,
    FallbackScheduler,
    RiskSignal,
    classify_risk_signal,
    parse_amazon_public_reviews_html,
)


class ToolAwareFakeModel(GenericFakeChatModel):
    """支持 bind_tools 的可控 FakeChatModel，用于离线验证真实 Deep Agents Tool Calling 闭环。"""

    def bind_tools(self, tools: Any, **kwargs: Any) -> Any:
        return self


class TestDeepAgentsAndFallback(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.harness_db = os.path.join(self.tmpdir.name, "harness.db")
        self.amazon_db = os.path.join(self.tmpdir.name, "amazon.db")
        ingest_reviews_batch(
            asin="B0CCXDC51S",
            site="DE",
            title="Fessceruna Women's Oversized Batwing Top",
            total_ratings=588,
            star_distribution={"5": 60, "4": 20, "3": 10, "2": 5, "1": 5},
            reviews=[
                {
                    "review_id": "RDE000001",
                    "stars": 2,
                    "title": "Zu groß",
                    "body": "Der Stoff ist gut, aber die Größe fällt viel zu groß aus.",
                    "variant": "Black / M",
                    "verified_purchase": 1,
                    "helpful_votes": 5,
                }
            ],
            db_path=self.amazon_db,
        )
        run_incremental_extraction("B0CCXDC51S", schema_name="apparel", db_path=self.amazon_db)
        self.registry = PluginRegistry()
        self.registry.discover_and_load({"amazon_db_path": self.amazon_db, "sandbox_root": self.tmpdir.name})

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_01_deep_agent_real_tool_calling_orchestration(self) -> None:
        """验证真正的 LangChain Deep Agents 自主发出 tool_call、执行确定性 Tool 并产出真实轨迹。"""
        fake_llm = ToolAwareFakeModel(
            messages=iter(
                [
                    AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "get_stratified_review_insights",
                                "args": {"asin": "B0CCXDC51S"},
                                "id": "call_insights_001",
                                "type": "tool_call",
                            }
                        ],
                    ),
                    AIMessage(content="根据确定性纠偏工具结果，B0CCXDC51S 核心差评集中在尺码偏大。"),
                ]
            )
        )
        res = run_harness_chat(
            username="admin",
            message="请分析 B0CCXDC51S 的差评痛点",
            registry=self.registry,
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            model_override=fake_llm,
        )
        self.assertEqual(res["engine_mode"], "deep_agents")
        self.assertEqual(len(res["tool_trace"]), 1)
        self.assertEqual(res["tool_trace"][0]["tool"], "get_stratified_review_insights")
        self.assertIn("B0CCXDC51S", res["tool_trace"][0]["result_summary"])
        self.assertIn("尺码偏大", res["reply"])

    def test_02_deep_agent_error_graceful_fallback(self) -> None:
        """验证模型上游异常时自动优雅降级至确定性插件兜底，绝不崩溃。"""
        update_harness_config("deepseek-chat", "medium", "balanced", db_path=self.harness_db)

        class BrokenModel(ToolAwareFakeModel):
            def _generate(self, *args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("Upstream 503 Gateway Timeout")

        res = run_harness_chat(
            username="ops",
            message="请分析 B0CCXDC51S",
            registry=self.registry,
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            model_override=BrokenModel(messages=iter([])),
        )
        self.assertEqual(res["engine_mode"], "deterministic_fallback")
        self.assertIn("B0CCXDC51S", res["reply"])

    def test_03_risk_signal_classifier_6_types(self) -> None:
        """验证 6 类风控信号识别准确率 100%。"""
        self.assertEqual(classify_risk_signal(status_code=429), RiskSignal.RATE_LIMIT_429)
        self.assertEqual(classify_risk_signal(status_code=503), RiskSignal.SERVICE_503)
        self.assertEqual(
            classify_risk_signal(status_code=200, final_url="https://www.amazon.de/ap/signin?openid=1"),
            RiskSignal.LOGIN_WALL,
        )
        self.assertEqual(
            classify_risk_signal(status_code=200, html="<html>Enter the characters you see below validateCaptcha</html>"),
            RiskSignal.CAPTCHA,
        )
        self.assertEqual(classify_risk_signal(status_code=200, html="<html></html>"), RiskSignal.EMPTY_SHELL)
        self.assertEqual(classify_risk_signal(error=TimeoutError("page goto timed out")), RiskSignal.TIMEOUT)

    def test_04_fallback_l1_login_wall_to_l2_public_seamless(self) -> None:
        """复现德站 B0CCXDC51S 命中 L1 登录墙后无缝切 L2 公开页（带德国本地邮编 10115）跑通。"""
        scheduler = FallbackScheduler()
        seen_postals: list[str] = []

        def l1_exec(asin: str, site: str, postal: str) -> dict[str, Any]:
            return {"status_code": 200, "final_url": "https://www.amazon.de/ap/signin", "html": "<input id='ap_email'>"}

        def l2_exec(asin: str, site: str, postal: str) -> dict[str, Any]:
            seen_postals.append(postal)
            html = (
                '<article class="arp-review" data-review-id="R2026DE001">'
                '<span>4,0 von 5 Sternen</span>'
                '<span data-hook="reviewTitle">Gute Qualität</span>'
                '<span data-hook="reviewText">Sehr angenehmer Stoff, fällt leicht locker aus.</span>'
                "</article>"
            ) + (" " * 250)
            return {"status_code": 200, "final_url": f"https://www.amazon.de/dp/{asin}", "html": html}

        result = scheduler.execute_with_fallback(
            asin="B0CCXDC51S",
            site="DE",
            executors={CrawlTier.L1_DIRECT: l1_exec, CrawlTier.L2_PUBLIC_ROTATED: l2_exec},
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.used_tier, CrawlTier.L2_PUBLIC_ROTATED.value)
        self.assertEqual(seen_postals, ["10115"])
        self.assertEqual(len(result.reviews), 1)
        self.assertEqual(result.events[0]["signal"], RiskSignal.LOGIN_WALL.value)
        self.assertEqual(result.events[0]["cooldown_sec"], 180)

    def test_05_exponential_cooldown_180_360_600_and_dynamic_ranking(self) -> None:
        """验证指数退避 180s -> 360s -> 600s 与按成功率动态重排。"""
        now = [datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)]
        scheduler = FallbackScheduler(clock=lambda: now[0])

        self.assertEqual(scheduler.record_failure(CrawlTier.L1_DIRECT, RiskSignal.RATE_LIMIT_429), 180)
        self.assertEqual(scheduler.record_failure(CrawlTier.L1_DIRECT, RiskSignal.RATE_LIMIT_429), 360)
        self.assertEqual(scheduler.record_failure(CrawlTier.L1_DIRECT, RiskSignal.RATE_LIMIT_429), 600)
        # 超过上限保持 600s
        self.assertEqual(scheduler.record_failure(CrawlTier.L1_DIRECT, RiskSignal.RATE_LIMIT_429), 600)

        # L2 成功一次，待 L1 冷却结束后，L2 成功率(1.0)高于 L1(0.0)应排第一
        scheduler.record_success(CrawlTier.L2_PUBLIC_ROTATED)
        now[0] = now[0] + timedelta(seconds=601)
        ranked = [t.tier for t in scheduler.get_ranked_available_tiers()]
        self.assertEqual(ranked[0], CrawlTier.L2_PUBLIC_ROTATED)
        self.assertEqual(ranked[-1], CrawlTier.L1_DIRECT)

    def test_06_all_tiers_cooldown_circuit_breaker(self) -> None:
        """验证全部策略进入冷却期时触发全局安全熔断。"""
        scheduler = FallbackScheduler()
        for tier in CrawlTier:
            scheduler.record_failure(tier, RiskSignal.CAPTCHA)
        res = scheduler.execute_with_fallback(asin="B0CCXDC51S", site="DE", executors={})
        self.assertFalse(res.ok)
        self.assertEqual(res.aborted_reason, "ALL_TIERS_IN_COOLDOWN")

    def test_07_amazon_2026_camelcase_dom_and_rufus_filter(self) -> None:
        """验证 Amazon 2026 驼峰 DOM (reviewText/reviewTitle) 解析及过滤 Rufus 标题 'Chat history'。"""
        html = """
        <article data-review-id="R2026CAMEL1">
            <span>2.0 out of 5 stars</span>
            <span data-hook="reviewTitle">Chat history</span>
            <span data-hook="reviewText">Battery died after one week of outdoor rain.</span>
        </article>
        """
        parsed = parse_amazon_public_reviews_html(html)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["review_id"], "R2026CAMEL1")
        self.assertEqual(parsed[0]["stars"], 2)
        self.assertEqual(parsed[0]["title"], "")
        self.assertIn("Battery died", parsed[0]["body"])


if __name__ == "__main__":
    unittest.main()
