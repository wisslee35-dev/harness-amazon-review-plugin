"""
LAOWU 二次开发 Harness 统一 Python SDK 入口（支持模型选择、推理强度、速度档位与技能开关）。

用法示例：
    from harness_sdk import HarnessSDKClient

    client = HarnessSDKClient(
        runtime_engine="dsh_sdk",              # "dsh_sdk" | "deep_agents"
        model="deepseek-flash",                # 模型选择
        reasoning_effort="high",               # 推理强度: off | low | medium | high | max
        speed_mode="fast",                     # 速度档位: fast | balanced | safe
        enabled_skills=["ops-bi", "mail-support"],  # 技能开关（留空=全部启用）
    )
    res = client.chat("请用 mail-support 汇报各站点健康度并拉取草稿")
    print(res["reply"], res["active_config"])
"""

from __future__ import annotations

import os
from typing import Any, Callable

from harness_core.agent_engine import run_harness_chat
from harness_core.config import (
    REASONING_EFFORTS,
    RUNTIME_ENGINES,
    SPEED_MODES,
    SUPPORTED_MODELS,
    get_harness_config,
    resolve_dsh_reasoning_effort,
    update_harness_config,
)
from harness_core.db_core import DEFAULT_HARNESS_DB
from harness_core.dsh_sdk_client import (
    DshSdkClient,
    detect_dsh_sdk_runtime,
    stage_sdk_skills_and_patch,
)
from harness_core.registry import DEFAULT_PLUGINS_DIR, PROJECT_ROOT, PluginRegistry


class HarnessSDKClient:
    """面向外部脚本、业务系统与二次开发工作台的统一 Harness Python SDK 客户端。"""

    def __init__(
        self,
        runtime_engine: str = "dsh_sdk",
        model: str = "deepseek-flash",
        reasoning_effort: str = "high",
        speed_mode: str = "balanced",
        enabled_skills: list[str] | None = None,
        username: str = "sdk_client",
        harness_db_path: str = DEFAULT_HARNESS_DB,
        sandbox_root: str = PROJECT_ROOT,
        plugins_dir: str = DEFAULT_PLUGINS_DIR,
        plugin_context: dict[str, Any] | None = None,
        persist_config: bool = False,
    ) -> None:
        if runtime_engine not in RUNTIME_ENGINES:
            raise ValueError(f"不支持的 runtime_engine: {runtime_engine}")
        if model not in SUPPORTED_MODELS:
            raise ValueError(f"不支持的模型: {model}")
        if reasoning_effort not in REASONING_EFFORTS:
            raise ValueError(f"不支持的推理强度: {reasoning_effort}")
        if speed_mode not in SPEED_MODES:
            raise ValueError(f"不支持的速度档位: {speed_mode}")

        self.runtime_engine = runtime_engine
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.speed_mode = speed_mode
        self.enabled_skills: list[str] = list(enabled_skills or [])
        self.username = username
        self.harness_db_path = harness_db_path
        self.sandbox_root = os.path.abspath(sandbox_root)

        self.registry = PluginRegistry(plugins_dir=plugins_dir)
        ctx = dict(plugin_context or {})
        ctx.setdefault("sandbox_root", self.sandbox_root)
        self.registry.discover_and_load(context=ctx)

        if persist_config:
            self.save_config(updated_by=username)

    def configure(
        self,
        runtime_engine: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        speed_mode: str | None = None,
        enabled_skills: list[str] | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        """动态调整四维参数（模型选择、推理强度、速度档位、技能开关）与运行底座。"""
        if runtime_engine is not None:
            if runtime_engine not in RUNTIME_ENGINES:
                raise ValueError(f"不支持的 runtime_engine: {runtime_engine}")
            self.runtime_engine = runtime_engine
        if model is not None:
            if model not in SUPPORTED_MODELS:
                raise ValueError(f"不支持的模型: {model}")
            self.model = model
        if reasoning_effort is not None:
            if reasoning_effort not in REASONING_EFFORTS:
                raise ValueError(f"不支持的推理强度: {reasoning_effort}")
            self.reasoning_effort = reasoning_effort
        if speed_mode is not None:
            if speed_mode not in SPEED_MODES:
                raise ValueError(f"不支持的速度档位: {speed_mode}")
            self.speed_mode = speed_mode
        if enabled_skills is not None:
            self.enabled_skills = [str(s).strip() for s in enabled_skills if str(s).strip()]

        if persist:
            return self.save_config(updated_by=self.username)
        return self.get_active_options()

    def save_config(self, updated_by: str = "sdk_client") -> dict[str, Any]:
        """将当前 SDK 配置持久化至 Harness 底座配置表。"""
        return update_harness_config(
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            speed_mode=self.speed_mode,
            updated_by=updated_by,
            db_path=self.harness_db_path,
            runtime_engine=self.runtime_engine,
            enabled_skills=self.enabled_skills,
        )

    def list_models(self) -> dict[str, dict[str, str]]:
        return dict(SUPPORTED_MODELS)

    def list_skills(self) -> list[dict[str, Any]]:
        cards = self.registry.to_public_cards()
        active_set = {p.plugin_id for p in self.registry.list_plugins(enabled_skills=self.enabled_skills or None)}
        for card in cards:
            card["enabled"] = card["skill_id"] in active_set
        return cards

    def get_active_options(self) -> dict[str, Any]:
        effort = REASONING_EFFORTS[self.reasoning_effort]
        speed = SPEED_MODES[self.speed_mode]
        active_plugins = self.registry.list_plugins(enabled_skills=self.enabled_skills or None)
        return {
            "runtime_engine": self.runtime_engine,
            "provider": SUPPORTED_MODELS[self.model]["provider"],
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "dsh_reasoning_effort": resolve_dsh_reasoning_effort(self.model, self.reasoning_effort),
            "speed_mode": self.speed_mode,
            "max_tokens": speed["max_tokens"],
            "batch_size": speed["batch_size"],
            "enabled_skills": [p.plugin_id for p in active_plugins],
            "tools_count": len(self.registry.get_all_tools(enabled_skills=self.enabled_skills or None)),
            "dsh_sdk_runtime": detect_dsh_sdk_runtime(PROJECT_ROOT),
        }

    def build_sdk_patch_preview(self) -> dict[str, Any]:
        """预览当前勾选技能生成的 `dsh --profile sdk --patch` 动态挂载清单（技能目录 + MCP 服务）。"""
        return stage_sdk_skills_and_patch(
            registry=self.registry,
            enabled_skills=self.enabled_skills or None,
            staging_root=os.path.join(self.sandbox_root, "data", "dsh_sdk_runtime"),
            project_root=PROJECT_ROOT,
        )

    def chat(
        self,
        message: str,
        runtime_engine: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        speed_mode: str | None = None,
        enabled_skills: list[str] | None = None,
        model_override: Any = None,
        dsh_sdk_runner_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """发送一轮对话请求，支持单次覆盖模型、推理强度、速度与技能列表。"""
        return run_harness_chat(
            username=self.username,
            message=message,
            registry=self.registry,
            harness_db_path=self.harness_db_path,
            sandbox_root=self.sandbox_root,
            model_override=model_override,
            runtime_engine_override=runtime_engine or self.runtime_engine,
            model_name_override=model or self.model,
            reasoning_effort_override=reasoning_effort or self.reasoning_effort,
            speed_mode_override=speed_mode or self.speed_mode,
            enabled_skills_override=enabled_skills if enabled_skills is not None else (self.enabled_skills or None),
            dsh_sdk_runner_override=dsh_sdk_runner_override,
        )


__all__ = [
    "DshSdkClient",
    "HarnessSDKClient",
    "detect_dsh_sdk_runtime",
    "get_harness_config",
    "stage_sdk_skills_and_patch",
]
