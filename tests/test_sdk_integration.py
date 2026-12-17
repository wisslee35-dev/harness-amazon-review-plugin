"""
DeepSeek Harness SDK 接入与四维控制（模型选择 / 推理强度 / 速度档位 / 技能开关）8 项自动化验收测试。
"""

from __future__ import annotations

import io
import json
import os
import queue
import tempfile
import threading
import unittest
from typing import Any

from fastapi.testclient import TestClient

from harness_core.dsh_sdk_client import (
    DshSdkClient,
    detect_dsh_sdk_runtime,
    stage_sdk_skills_and_patch,
)
from harness_core.registry import PROJECT_ROOT, PluginRegistry
from harness_core.server import create_harness_app
from harness_sdk import HarnessSDKClient


class _InMemoryLineStream:
    """线程安全的内存行流，用于 100% 离线复现 JSON-RPC 2.0 stdio 双工协议。"""

    def __init__(self) -> None:
        self._q: queue.Queue[str | None] = queue.Queue()
        self._buf = ""

    def write(self, data: str) -> int:
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._q.put(line + "\n")
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self._q.put(None)

    def __iter__(self):
        return self

    def __next__(self) -> str:
        item = self._q.get()
        if item is None:
            raise StopIteration
        return item


class _MockDshSdkSubprocess:
    """模拟 `@deepseek-ai/dsh --profile sdk` 的 JSON-RPC 2.0 服务端进程。"""

    def __init__(self, captured: dict[str, Any]) -> None:
        self.stdin = _InMemoryLineStream()
        self.stdout = _InMemoryLineStream()
        self.stderr = io.StringIO("")
        self.pid = 99999
        self._captured = captured
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _emit(self, obj: dict[str, Any]) -> None:
        self.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def _serve(self) -> None:
        for raw in self.stdin:
            msg = json.loads(raw)
            method = msg.get("method")
            req_id = msg.get("id")
            params = msg.get("params") or {}

            if method == "initialize":
                self._captured["initialize"] = params
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"serverInfo": {"name": "deepseek-harness-sdk-runtime", "version": "0.0.1"}},
                    }
                )
            elif method == "session/query":
                sid = params["sessionId"]
                self._captured["query"] = params
                # 先向客户端发一次 approval/request 验证双向 RPC
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": 9001,
                        "method": "approval/request",
                        "params": {"sessionId": sid, "toolName": "mcp__mail-support__mail_list_stores_health"},
                    }
                )
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {"kind": "prompt", "messageId": "msg-001"},
                    }
                )
            elif "id" in msg and msg["id"] == 9001 and "result" in msg:
                self._captured["approval_reply"] = msg["result"]
            elif method == "session/wait":
                sid = params["sessionId"]
                # 推送真实 session.event（含工具调用、工具返回、助手最终文本）
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "session.event",
                        "params": {
                            "sessionId": sid,
                            "event": {
                                "type": "message",
                                "message": {
                                    "role": "assistant",
                                    "content": [
                                        {
                                            "type": "tool_use",
                                            "id": "call_1",
                                            "name": "mcp__mail-support__mail_list_stores_health",
                                            "input": {},
                                        }
                                    ],
                                },
                            },
                        },
                    }
                )
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "session.event",
                        "params": {
                            "sessionId": sid,
                            "event": {
                                "type": "message",
                                "message": {
                                    "role": "tool",
                                    "toolCallId": "call_1",
                                    "content": [{"type": "text", "text": '{"stores": 3, "zero_secret": true}'}],
                                },
                            },
                        },
                    }
                )
                self._emit(
                    {
                        "jsonrpc": "2.0",
                        "method": "session.event",
                        "params": {
                            "sessionId": sid,
                            "event": {
                                "type": "message",
                                "message": {
                                    "role": "assistant",
                                    "content": [
                                        {
                                            "type": "text",
                                            "text": "通过 DSH SDK 成功核查 3 个欧美站点邮箱，均保持零主凭证暴露。",
                                        }
                                    ],
                                },
                            },
                        },
                    }
                )
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "shutdown":
                self._emit({"jsonrpc": "2.0", "id": req_id, "result": {}})
                self.stdout.close()
                return

    def terminate(self) -> None:
        self.stdin.close()
        self.stdout.close()


class TestHarnessSdkIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.harness_db = os.path.join(self.tmpdir.name, "harness.db")
        self.mail_db = os.path.join(self.tmpdir.name, "mail_support.db")
        self.export_dir = os.path.join(self.tmpdir.name, "exports")
        os.makedirs(self.export_dir, exist_ok=True)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_01_dsh_sdk_runtime_detected_locally(self) -> None:
        """验证本地已安装 `@deepseek-ai/dsh` SDK 运行时且可被自动探测。"""
        rt = detect_dsh_sdk_runtime(PROJECT_ROOT)
        self.assertTrue(rt["available"])
        self.assertEqual(rt["protocol"], "json-rpc-2.0-stdio")
        self.assertTrue(rt["dsh_cmd"].endswith("dsh.cmd"))

    def test_02_dynamic_skill_filter_and_patch_yaml_generation(self) -> None:
        """验证按 enabled_skills 动态生成 kebab-case 技能目录与按需裁剪的 MCP `--patch` YAML。"""
        reg = PluginRegistry()
        reg.discover_and_load({"mail_db_path": self.mail_db, "sandbox_root": self.tmpdir.name})

        # 仅勾选 amazon_review + mail-support，不勾选 ops-bi
        stage = stage_sdk_skills_and_patch(
            registry=reg,
            enabled_skills=["amazon_review", "mail-support"],
            staging_root=os.path.join(self.tmpdir.name, "sdk_stage"),
            project_root=PROJECT_ROOT,
        )
        self.assertEqual(sorted(stage["staged_skills"]), ["amazon-review", "mail-support"])
        self.assertEqual(sorted(stage["mcp_servers"]), ["amazon-review", "mail-support"])
        self.assertNotIn("ops-bi", stage["mcp_servers"])

        # 验证 amazon_review frontmatter 已自动规范化为 kebab-case (amazon-review)
        norm_md = open(os.path.join(stage["skills_dir"], "amazon-review", "SKILL.md"), "r", encoding="utf-8").read()
        self.assertIn("name: amazon-review", norm_md)

        patch_txt = open(stage["patch_path"], "r", encoding="utf-8").read()
        self.assertIn("skill-filesystem", patch_txt)
        self.assertIn("mcp_mail_support.py", patch_txt)
        self.assertNotIn("mcp_ops_bi.py", patch_txt)

    def test_03_dsh_sdk_jsonrpc_wire_protocol_full_roundtrip(self) -> None:
        """验证 DshSdkClient 完整 JSON-RPC 2.0 协议：initialize(模型/推理/速度) -> query -> approval -> wait -> shutdown。"""
        captured: dict[str, Any] = {}

        def mock_factory(cmd: list[str], cwd: str, env: dict[str, str]) -> _MockDshSdkSubprocess:
            captured["cmd"] = cmd
            return _MockDshSdkSubprocess(captured)

        with DshSdkClient(
            cwd=self.tmpdir.name,
            patch_path="demo_patch.yml",
            process_factory=mock_factory,
        ) as sdk:
            init_res = sdk.initialize(
                provider="deepseek-official",
                model="deepseek-v4-pro",
                reasoning_effort="max",
                max_tokens=8192,
                approval_requests=True,
            )
            self.assertEqual(init_res["serverInfo"]["name"], "deepseek-harness-sdk-runtime")
            self.assertEqual(captured["initialize"]["model"], "deepseek-v4-pro")
            self.assertEqual(captured["initialize"]["reasoningEffort"], "max")
            self.assertEqual(captured["initialize"]["maxTokens"], 8192)
            self.assertIn("--patch", captured["cmd"])

            res = sdk.query_and_wait("查看各站点健康度")
            self.assertIn("3 个欧美站点邮箱", res["reply"])
            self.assertEqual(len(res["tool_trace"]), 1)
            self.assertEqual(res["tool_trace"][0]["tool"], "mcp__mail-support__mail_list_stores_health")
            self.assertEqual(captured["approval_reply"]["outcome"], "allowed-once")

    def test_04_harness_sdk_client_four_controls_and_skill_isolation(self) -> None:
        """验证对外 Python SDK (`HarnessSDKClient`) 四维控制：模型、推理强度、速度、技能开关全生效。"""
        sdk_calls: list[dict[str, Any]] = []

        def fake_sdk_runner(req_spec: dict[str, Any]) -> dict[str, Any]:
            sdk_calls.append(req_spec)
            return {
                "reply": f"[DSH-SDK:{req_spec['model']}|{req_spec['reasoning_effort']}|{req_spec['max_tokens']}] 完成",
                "tool_trace": [{"tool": "mcp__ops-bi__bi_scan_business_anomalies", "args": {}, "result_summary": "OK"}],
            }

        client = HarnessSDKClient(
            runtime_engine="dsh_sdk",
            model="deepseek-flash",
            reasoning_effort="low",
            speed_mode="fast",
            enabled_skills=["ops-bi"],
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"mail_db_path": self.mail_db, "export_dir": self.export_dir},
            persist_config=True,
        )

        opts = client.get_active_options()
        self.assertEqual(opts["runtime_engine"], "dsh_sdk")
        self.assertEqual(opts["model"], "deepseek-flash")
        self.assertEqual(opts["dsh_reasoning_effort"], "low")
        self.assertEqual(opts["max_tokens"], 2048)
        self.assertEqual(opts["enabled_skills"], ["ops-bi"])
        self.assertEqual(opts["tools_count"], 11)

        # 第一次调用：使用初始配置（flash / low / fast / 仅 ops-bi）
        r1 = client.chat("扫描全站异常", dsh_sdk_runner_override=fake_sdk_runner)
        self.assertEqual(r1["engine_mode"], "dsh_sdk")
        self.assertEqual(r1["model_used"], "dsh_sdk:deepseek-flash")
        self.assertEqual(sdk_calls[-1]["max_tokens"], 2048)
        self.assertEqual(sdk_calls[-1]["staged_skills"], ["ops-bi"])
        self.assertEqual(sdk_calls[-1]["mcp_servers"], ["ops-bi"])

        # 动态切换至旗舰模型 + 极限推理 + 稳健速度 + 仅启用 mail-support
        client.configure(
            model="deepseek-v4-pro",
            reasoning_effort="max",
            speed_mode="safe",
            enabled_skills=["mail-support"],
            persist=True,
        )
        r2 = client.chat("拉取邮件草稿", dsh_sdk_runner_override=fake_sdk_runner)
        self.assertEqual(r2["active_config"]["model"], "deepseek-v4-pro")
        self.assertEqual(r2["active_config"]["dsh_reasoning_effort"], "max")
        self.assertEqual(r2["active_config"]["max_tokens"], 8192)
        self.assertEqual(r2["active_config"]["enabled_skills"], ["mail-support"])
        self.assertEqual(sdk_calls[-1]["mcp_servers"], ["mail-support"])

    def test_05_fastapi_four_controls_and_sdk_status_and_rbac(self) -> None:
        """验证 FastAPI 配置接口、/api/harness/sdk/status、技能裁剪与 RBAC 403 拦截。"""
        app = create_harness_app(
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"mail_db_path": self.mail_db, "export_dir": self.export_dir},
        )
        client = TestClient(app)

        ops_tok = client.post("/api/auth/login", json={"username": "ops", "password": "ops123"}).json()["token"]
        adm_tok = client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).json()["token"]
        ops_h = {"Authorization": f"Bearer {ops_tok}"}
        adm_h = {"Authorization": f"Bearer {adm_tok}"}

        # ops 尝试修改底座配置被拦 403
        self.assertEqual(
            client.put(
                "/api/harness/config",
                headers=ops_h,
                json={
                    "runtime_engine": "dsh_sdk",
                    "model": "deepseek-flash",
                    "reasoning_effort": "high",
                    "speed_mode": "fast",
                    "enabled_skills": ["mail-support"],
                },
            ).status_code,
            403,
        )

        # admin 切换为 DSH SDK + deepseek-v4-pro + max + safe + 仅启用 ops-bi & mail-support
        r_put = client.put(
            "/api/harness/config",
            headers=adm_h,
            json={
                "runtime_engine": "dsh_sdk",
                "model": "deepseek-v4-pro",
                "reasoning_effort": "max",
                "speed_mode": "safe",
                "enabled_skills": ["ops-bi", "mail-support"],
            },
        )
        self.assertEqual(r_put.status_code, 200)
        cfg = r_put.json()
        self.assertEqual(cfg["runtime_engine"], "dsh_sdk")
        self.assertEqual(cfg["model"], "deepseek-v4-pro")
        self.assertEqual(cfg["dsh_reasoning_effort"], "max")
        self.assertEqual(cfg["max_tokens"], 8192)

        # /api/harness/sdk/status 精准反映裁剪后的 21 项 Tool 与 2 个 MCP Server
        r_status = client.get("/api/harness/sdk/status", headers=ops_h)
        self.assertEqual(r_status.status_code, 200)
        st = r_status.json()
        self.assertTrue(st["dsh_sdk_runtime"]["available"])
        self.assertEqual(st["tools_count"], 21)
        self.assertEqual(sorted(st["mcp_servers"]), ["mail-support", "ops-bi"])

        # /api/harness/skills 准确标记 enabled=True/False
        skills_map = {s["skill_id"]: s["enabled"] for s in client.get("/api/harness/skills", headers=ops_h).json()["skills"]}
        self.assertTrue(skills_map["ops-bi"])
        self.assertTrue(skills_map["mail-support"])
        self.assertFalse(skills_map["amazon_review"])

    def test_06_disabled_skill_blocked_in_offline_fallback(self) -> None:
        """验证关闭某个技能后，即使在离线兜底模式下也不会误触发已禁用的业务插件。"""
        client = HarnessSDKClient(
            runtime_engine="deep_agents",
            model="local-rule",
            reasoning_effort="low",
            speed_mode="fast",
            enabled_skills=["mail-support"],
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"mail_db_path": self.mail_db, "export_dir": self.export_dir},
        )
        # 问邮件客服 -> 命中已启用的 mail-support
        r_mail = client.chat("请检查邮件客服草稿队列")
        self.assertIn("离线确定性邮件客服模式", r_mail["reply"])

        # 问 BI 数仓 -> ops-bi 已关闭，绝不触发 ops-bi 兜底
        r_bi = client.chat("请运行经营数仓异常雷达")
        self.assertNotIn("离线确定性 BI 模式", r_bi["reply"])
        self.assertIn("mail-support", r_bi["reply"])

    def test_07_real_local_dsh_sdk_live_initialize_handshake(self) -> None:
        """真实拉起本机 `@deepseek-ai/dsh --profile sdk` 子进程，验证真 JSON-RPC 2.0 `initialize` 握手与优雅退出。"""
        rt = detect_dsh_sdk_runtime(PROJECT_ROOT)
        if not rt["available"]:
            self.skipTest("dsh runtime not installed")

        reg = PluginRegistry()
        reg.discover_and_load({"mail_db_path": self.mail_db, "sandbox_root": self.tmpdir.name})
        stage = stage_sdk_skills_and_patch(
            registry=reg,
            enabled_skills=["mail-support"],
            staging_root=os.path.join(self.tmpdir.name, "live_sdk"),
            project_root=PROJECT_ROOT,
            startup_wait_ms=1000,
        )

        # 使用真本地 dsh.cmd --profile sdk 完成 initialize 握手（无需真正发起外网 LLM 请求）
        with DshSdkClient(
            cwd=PROJECT_ROOT,
            dsh_cmd=rt["dsh_cmd"],
            patch_path=stage["patch_path"],
            extra_env={"DEEPSEEK_API_KEY": "sk-local-handshake-smoke-test"},
        ) as sdk:
            init_res = sdk.initialize(
                provider="deepseek-official",
                model="deepseek-flash",
                reasoning_effort="low",
                max_tokens=2048,
                timeout=25.0,
            )
            self.assertEqual(init_res["serverInfo"]["name"], "deepseek-harness-sdk-runtime")

    def test_08_workbench_ui_contains_four_control_selectors(self) -> None:
        """验证桌面工作台前端 HTML 包含四维控制面板（底座/模型/推理强度/速度/技能开关）。"""
        html = open(os.path.join(PROJECT_ROOT, "harness_core", "static", "index.html"), "r", encoding="utf-8").read()
        self.assertIn("DSH SDK", html)
        self.assertIn("模型选择", html)
        self.assertIn("推理强度", html)
        self.assertIn("速度档位", html)
        self.assertIn("技能开关", html)
        self.assertIn("toggleSkillSelection", html)

    def test_09_gemini_four_controls_and_pi_ai_patch(self) -> None:
        """验证 Gemini 官方模型四维参数映射（含 gemini-4-neon max->xhigh）与 pi-ai 补丁生成。"""
        captured_specs: list[dict[str, Any]] = []

        def fake_runner(spec: dict[str, Any]) -> dict[str, Any]:
            captured_specs.append(spec)
            return {"reply": f"[Gemini:{spec['model']}|{spec['reasoning_effort']}] OK", "tool_trace": []}

        client = HarnessSDKClient(
            runtime_engine="dsh_sdk",
            model="gemini-4-neon",
            reasoning_effort="max",
            speed_mode="fast",
            enabled_skills=["ops-bi", "mail-support"],
            harness_db_path=self.harness_db,
            sandbox_root=self.tmpdir.name,
            plugin_context={"mail_db_path": self.mail_db, "export_dir": self.export_dir},
        )
        opts = client.get_active_options()
        self.assertEqual(opts["provider"], "google")
        self.assertEqual(opts["dsh_reasoning_effort"], "xhigh")
        self.assertEqual(opts["max_tokens"], 2048)

        res = client.chat("运行异常雷达并检查客服邮箱", dsh_sdk_runner_override=fake_runner)
        self.assertEqual(res["engine_mode"], "dsh_sdk")
        self.assertEqual(res["model_used"], "dsh_sdk:gemini-4-neon")
        self.assertEqual(captured_specs[-1]["provider"], "google")
        self.assertEqual(captured_specs[-1]["model"], "gemini-4-neon")
        self.assertEqual(captured_specs[-1]["reasoning_effort"], "xhigh")

        patch_txt = open(captured_specs[-1]["patch_path"], "r", encoding="utf-8").read()
        self.assertIn("@deepseek-ai/dsh-llm-pi-ai/provider", patch_txt)
        self.assertIn("apiKeyEnv: GEMINI_API_KEY", patch_txt)
        self.assertNotIn("AIza", patch_txt)

    def test_10_real_local_dsh_sdk_live_gemini_initialize_handshake(self) -> None:
        """真实拉起本机 `@deepseek-ai/dsh --profile sdk`，验证 `provider=google` + `gemini-4-neon` 真握手！"""
        rt = detect_dsh_sdk_runtime(PROJECT_ROOT)
        if not rt["available"]:
            self.skipTest("dsh runtime not installed")

        reg = PluginRegistry()
        reg.discover_and_load({"mail_db_path": self.mail_db, "sandbox_root": self.tmpdir.name})
        stage = stage_sdk_skills_and_patch(
            registry=reg,
            enabled_skills=["mail-support"],
            staging_root=os.path.join(self.tmpdir.name, "live_gemini_sdk"),
            project_root=PROJECT_ROOT,
            startup_wait_ms=1000,
        )

        with DshSdkClient(
            cwd=PROJECT_ROOT,
            dsh_cmd=rt["dsh_cmd"],
            patch_path=stage["patch_path"],
            extra_env={"GEMINI_API_KEY": "test-local-handshake-key"},
        ) as sdk:
            init_res = sdk.initialize(
                provider="google",
                model="gemini-4-neon",
                reasoning_effort="high",
                max_tokens=4096,
                timeout=25.0,
            )
            self.assertEqual(init_res["serverInfo"]["name"], "deepseek-harness-sdk-runtime")


if __name__ == "__main__":
    unittest.main(verbosity=2)
