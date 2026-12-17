"""
统一 Harness Agent 运行时引擎（双内核：官方 DeepSeek Harness SDK + LangChain Deep Agents + 离线确定性兜底）。

核心设计：
1. 四维全量可控：模型选择（model）、推理强度（reasoning_effort）、速度档位（speed_mode）、技能开关（enabled_skills）；
2. 双内核自由切换：
   - `dsh_sdk`：通过 `DshSdkClient` 经 JSON-RPC 2.0 stdio 协议驱动本地 `@deepseek-ai/dsh --profile sdk`，
     自动按 `enabled_skills` 动态生成 `--patch` YAML 挂载对应 `SKILL.md` 与 MCP Server；
   - `deep_agents`：通过 `deepagents.create_deep_agent` + `FilesystemBackend(virtual_mode=True)` + `SkillsMiddleware`
     按 `enabled_skills` 过滤注入确定性 Tool 与规程；
3. 优雅降级闭环：任一在线引擎不可用/未配 Key/选 `local-rule` 时自动无缝回退至确定性兜底，绝不崩溃。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from langchain_core.messages import AIMessage, ToolMessage
from langchain_openai import ChatOpenAI

from harness_core.config import (
    REASONING_EFFORTS,
    RUNTIME_ENGINES,
    SPEED_MODES,
    SUPPORTED_MODELS,
    get_harness_config,
    resolve_dsh_reasoning_effort,
)
from harness_core.db_core import DEFAULT_HARNESS_DB, get_harness_conn, init_harness_db, utc_now_iso
from harness_core.dsh_sdk_client import (
    DshSdkClient,
    detect_dsh_sdk_runtime,
    stage_sdk_skills_and_patch,
)
from harness_core.registry import PROJECT_ROOT, PluginRegistry


def _resolve_effective_config(
    base_cfg: dict[str, Any],
    runtime_engine: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    speed_mode: str | None = None,
    enabled_skills: list[str] | None = None,
) -> dict[str, Any]:
    cfg = dict(base_cfg)
    if runtime_engine and runtime_engine in RUNTIME_ENGINES:
        cfg["runtime_engine"] = runtime_engine
    if model and model in SUPPORTED_MODELS:
        cfg["model"] = model
    if reasoning_effort and reasoning_effort in REASONING_EFFORTS:
        cfg["reasoning_effort"] = reasoning_effort
    if speed_mode and speed_mode in SPEED_MODES:
        cfg["speed_mode"] = speed_mode
    if enabled_skills is not None:
        cfg["enabled_skills"] = [str(s).strip() for s in enabled_skills if str(s).strip()]

    effort_meta = REASONING_EFFORTS.get(cfg["reasoning_effort"], REASONING_EFFORTS["medium"])
    speed_meta = SPEED_MODES.get(cfg["speed_mode"], SPEED_MODES["balanced"])
    model_meta = SUPPORTED_MODELS.get(cfg["model"], SUPPORTED_MODELS["deepseek-chat"])

    cfg["provider"] = model_meta["provider"]
    cfg["dsh_reasoning_effort"] = resolve_dsh_reasoning_effort(cfg["model"], cfg["reasoning_effort"])
    cfg["temperature"] = effort_meta["temperature"]
    cfg["reasoning_hint"] = effort_meta["prompt_hint"]
    cfg["batch_size"] = speed_meta["batch_size"]
    cfg["max_tokens"] = speed_meta["max_tokens"]
    cfg["timeout_sec"] = speed_meta["timeout_sec"]
    return cfg


def _build_system_prompt(
    harness_cfg: dict[str, Any],
    registry: PluginRegistry,
    enabled_skills: list[str] | None = None,
) -> str:
    active_plugins = registry.list_plugins(enabled_skills=enabled_skills)
    skill_summary = "\n".join(
        f"- `{p.plugin_id}` ({p.name}): {p.description}"
        for p in active_plugins
    ) or "- 暂无已启用技能插件"
    return (
        "你是跨境电商 AI 自动化工作台统一 Harness Agent。\n"
        "必须严格遵守以下工程铁律：\n"
        "1. 【算术归代码，解读归 AI】绝不允许自己心算或编造任何统计数字、评分、百分比或评论数量，"
        "所有业务数据必须通过调用已注册的确定性 Tool 获取；\n"
        "2. 【按需遵循 SKILL.md】先阅读对应业务插件的 SKILL.md 规程，再按流程编排调用工具；\n"
        "3. 【沙箱隔离】文件操作仅允许在受控沙箱目录内进行，禁止越权访问外部路径。\n\n"
        f"当前推理档位要求（{harness_cfg['reasoning_effort']}）：{harness_cfg['reasoning_hint']}\n"
        f"当前速度档位（{harness_cfg['speed_mode']}）：batch_size={harness_cfg.get('batch_size', 6)}, "
        f"max_tokens={harness_cfg.get('max_tokens', 4096)}\n\n"
        f"本次对话已启用的业务技能：\n{skill_summary}"
    )


def _extract_tool_trace_from_messages(messages: list[Any]) -> list[dict[str, Any]]:
    """从 Deep Agents / LangGraph 执行结果消息流中提取真实的 Tool Call 与 Tool 输出轨迹。"""
    trace: list[dict[str, Any]] = []
    tool_outputs: dict[str, str] = {}

    for msg in messages:
        if isinstance(msg, ToolMessage):
            call_id = getattr(msg, "tool_call_id", "") or ""
            content = msg.content if isinstance(msg.content, str) else json.dumps(msg.content, ensure_ascii=False)
            tool_outputs[call_id] = content[:300]

    for msg in messages:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                call_id = tc.get("id", "")
                trace.append(
                    {
                        "tool": tc.get("name", "unknown"),
                        "args": tc.get("args", {}),
                        "result_summary": tool_outputs.get(call_id, ""),
                    }
                )
    return trace


def _extract_final_reply(messages: list[Any]) -> str:
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            content = msg.content
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                text_parts = [
                    p.get("text", "") if isinstance(p, dict) else str(p)
                    for p in content
                ]
                joined = "\n".join(x for x in text_parts if x).strip()
                if joined:
                    return joined
    return ""


def build_deep_agent(
    registry: PluginRegistry,
    harness_cfg: dict[str, Any],
    sandbox_root: str = PROJECT_ROOT,
    model_override: Any = None,
):
    """构建真实的 LangChain Deep Agents 实例（支持按 enabled_skills 精准裁剪工具与技能）。"""
    enabled_skills = harness_cfg.get("enabled_skills") or None

    if model_override is not None:
        llm = model_override
    else:
        provider = harness_cfg.get("provider", "deepseek-api-key")
        if provider == "google":
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            base_url = os.getenv("GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai/").strip()
            model_for_api = harness_cfg["model"]
        elif provider == "OpenAI":
            api_key = (os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
            base_url = (os.getenv("OPENAI_BASE_URL") or os.getenv("LLM_BASE_URL") or "https://api.openai.com/v1").strip()
            model_for_api = harness_cfg["model"]
        else:
            api_key = (os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or "").strip()
            base_url = (os.getenv("LLM_BASE_URL") or os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
            # 将 DSH 官方模型名映射到 API 兼容名，确保从 DSH SDK 降级到 Deep Agents 时平滑可用
            model_for_api = harness_cfg["model"]
            if model_for_api == "deepseek-flash":
                model_for_api = "deepseek-chat"
            elif model_for_api == "deepseek-v4-pro":
                model_for_api = "deepseek-reasoner"
        llm = ChatOpenAI(
            model=model_for_api,
            api_key=api_key,
            base_url=base_url,
            temperature=harness_cfg.get("temperature", 0.2),
            max_tokens=harness_cfg.get("max_tokens", 4096),
            timeout=harness_cfg.get("timeout_sec", 60),
        )

    backend = FilesystemBackend(root_dir=sandbox_root, virtual_mode=True)
    skills_paths = ["/plugins/"] if os.path.isdir(os.path.join(sandbox_root, "plugins")) else None

    return create_deep_agent(
        model=llm,
        tools=registry.get_all_tools(enabled_skills=enabled_skills),
        system_prompt=_build_system_prompt(harness_cfg, registry, enabled_skills=enabled_skills),
        skills=skills_paths,
        backend=backend,
        name="crossborder_harness_agent",
    )


def _run_dsh_sdk_turn(
    message: str,
    registry: PluginRegistry,
    harness_cfg: dict[str, Any],
    sandbox_root: str = PROJECT_ROOT,
    dsh_sdk_runner_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    通过官方 `@deepseek-ai/dsh --profile sdk` JSON-RPC 2.0 协议执行单轮对话：
    - 动态按 `enabled_skills` 打包技能目录与 MCP Server 到 `--patch` YAML；
    - 透传 `model`、`reasoningEffort`、`maxTokens`；
    - 返回标准化的 `reply` 与 `tool_trace`。
    """
    enabled_skills = harness_cfg.get("enabled_skills") or None
    stage = stage_sdk_skills_and_patch(
        registry=registry,
        enabled_skills=enabled_skills,
        staging_root=os.path.join(sandbox_root, "data", "dsh_sdk_runtime"),
        project_root=PROJECT_ROOT,
    )

    cfg_provider = harness_cfg.get("provider", "deepseek-official")
    if cfg_provider == "google":
        provider = "google"
        sdk_model = harness_cfg["model"]
    else:
        api_key = (os.getenv("DEEPSEEK_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
        has_api_key = bool(api_key) and api_key != "your_api_key_here"
        # DSH SDK 规则：deepseek-official 为内置通用官方路由（支持 API Key 认证），若无 Key 可尝试 deepseek-account
        provider = "deepseek-official" if has_api_key else (cfg_provider or "deepseek-official")
        if provider == "deepseek-api-key":
            provider = "deepseek-official"

        sdk_model = harness_cfg["model"]
        if sdk_model == "deepseek-chat":
            sdk_model = "deepseek-flash"
        elif sdk_model == "deepseek-reasoner":
            sdk_model = "deepseek-v4-pro"

    req_spec = {
        "message": message,
        "cwd": sandbox_root,
        "provider": provider,
        "model": sdk_model,
        "reasoning_effort": harness_cfg.get("dsh_reasoning_effort", "high"),
        "max_tokens": harness_cfg.get("max_tokens", 4096),
        "timeout_sec": harness_cfg.get("timeout_sec", 75),
        "patch_path": stage["patch_path"],
        "staged_skills": stage["staged_skills"],
        "mcp_servers": stage["mcp_servers"],
    }

    if callable(dsh_sdk_runner_override):
        return dsh_sdk_runner_override(req_spec)

    rt = detect_dsh_sdk_runtime(PROJECT_ROOT)
    if not rt["available"]:
        raise RuntimeError("本地未检测到 @deepseek-ai/dsh SDK 运行时")

    with DshSdkClient(
        cwd=sandbox_root,
        dsh_cmd=rt["dsh_cmd"],
        patch_path=stage["patch_path"],
    ) as sdk:
        sdk.initialize(
            provider=provider,
            model=sdk_model,
            reasoning_effort=req_spec["reasoning_effort"],
            max_tokens=req_spec["max_tokens"],
            timeout=25.0,
        )
        return sdk.query_and_wait(
            prompt=message,
            timeout=float(req_spec["timeout_sec"]),
        )


def _run_plugin_deterministic_fallback(
    registry: PluginRegistry,
    message: str,
    enabled_skills: list[str] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """当选择 local-rule、未配置 API Key 或上游异常时的确定性降级（遵守 enabled_skills 开关）。"""
    for spec in registry.list_plugins(enabled_skills=enabled_skills):
        if callable(spec.fallback_handler):
            res = spec.fallback_handler(message)
            if res:
                return res.get("reply", ""), res.get("tool_trace", [])
    active_names = [p.plugin_id for p in registry.list_plugins(enabled_skills=enabled_skills)]
    return (
        f"已收到指令「{message}」（当前处于离线确定性模式，已启用技能：{active_names}；"
        "请配置 LLM_API_KEY/DEEPSEEK_API_KEY 或切换至 DSH SDK / Deep Agents 在线模型以启用自主编排）。",
        [],
    )


def run_harness_chat(
    username: str,
    message: str,
    registry: PluginRegistry,
    harness_db_path: str = DEFAULT_HARNESS_DB,
    sandbox_root: str = PROJECT_ROOT,
    model_override: Any = None,
    runtime_engine_override: str | None = None,
    model_name_override: str | None = None,
    reasoning_effort_override: str | None = None,
    speed_mode_override: str | None = None,
    enabled_skills_override: list[str] | None = None,
    dsh_sdk_runner_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """统一对话入口：支持 DSH SDK / Deep Agents 双内核与模型/推理/速度/技能四维动态控制，并按用户隔离落库。"""
    init_harness_db(harness_db_path)
    base_cfg = get_harness_config(harness_db_path)
    harness_cfg = _resolve_effective_config(
        base_cfg,
        runtime_engine=runtime_engine_override,
        model=model_name_override,
        reasoning_effort=reasoning_effort_override,
        speed_mode=speed_mode_override,
        enabled_skills=enabled_skills_override,
    )

    cfg_provider = harness_cfg.get("provider", "deepseek-api-key")
    if cfg_provider == "google":
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        has_api_key = bool(api_key) and api_key != "your_gemini_api_key_here"
    elif cfg_provider == "OpenAI":
        api_key = (os.getenv("OPENAI_API_KEY") or os.getenv("LLM_API_KEY") or "").strip()
        has_api_key = bool(api_key) and api_key != "your_api_key_here"
    else:
        api_key = (os.getenv("LLM_API_KEY") or os.getenv("DEEPSEEK_API_KEY") or "").strip()
        has_api_key = bool(api_key) and api_key != "your_api_key_here"
    model_name = harness_cfg["model"]
    runtime_engine = harness_cfg["runtime_engine"]
    enabled_skills = harness_cfg.get("enabled_skills") or None
    active_skill_ids = [p.plugin_id for p in registry.list_plugins(enabled_skills=enabled_skills)]

    trace: list[dict[str, Any]] = []
    reply = ""
    used_model = "local-rule"
    engine_mode = "deterministic_fallback"

    want_dsh_sdk = (
        dsh_sdk_runner_override is not None
        or (runtime_engine == "dsh_sdk" and model_name != "local-rule" and model_override is None)
    )

    if want_dsh_sdk:
        try:
            sdk_res = _run_dsh_sdk_turn(
                message=message,
                registry=registry,
                harness_cfg=harness_cfg,
                sandbox_root=sandbox_root,
                dsh_sdk_runner_override=dsh_sdk_runner_override,
            )
            reply = str(sdk_res.get("reply") or "").strip()
            trace = list(sdk_res.get("tool_trace") or [])
            if reply:
                used_model = f"dsh_sdk:{model_name}"
                engine_mode = "dsh_sdk"
            else:
                reply, trace = _run_plugin_deterministic_fallback(registry, message, enabled_skills=enabled_skills)
                used_model = "dsh_sdk-empty-fallback"
        except Exception as exc:
            reply, trace = _run_plugin_deterministic_fallback(registry, message, enabled_skills=enabled_skills)
            used_model = f"dsh_sdk-error-fallback({type(exc).__name__})"
            engine_mode = "deterministic_fallback"
    else:
        use_deep_agent = model_override is not None or (model_name != "local-rule" and has_api_key)
        if use_deep_agent:
            try:
                agent = build_deep_agent(
                    registry=registry,
                    harness_cfg=harness_cfg,
                    sandbox_root=sandbox_root,
                    model_override=model_override,
                )
                result = agent.invoke({"messages": [{"role": "user", "content": message}]})
                msgs = result.get("messages", [])
                trace = _extract_tool_trace_from_messages(msgs)
                reply = _extract_final_reply(msgs)
                if reply:
                    used_model = f"deepagents:{model_name}" if model_override is None else "deepagents:test_model"
                    engine_mode = "deep_agents"
                else:
                    reply, trace = _run_plugin_deterministic_fallback(registry, message, enabled_skills=enabled_skills)
                    used_model = "local-rule-empty-fallback"
            except Exception as exc:
                reply, trace = _run_plugin_deterministic_fallback(registry, message, enabled_skills=enabled_skills)
                used_model = f"local-rule-error-fallback({type(exc).__name__})"
                engine_mode = "deterministic_fallback"
        else:
            reply, trace = _run_plugin_deterministic_fallback(registry, message, enabled_skills=enabled_skills)

    now = utc_now_iso()
    conn = get_harness_conn(harness_db_path)
    try:
        conn.execute(
            "INSERT INTO agent_messages (username, role, content, tool_trace_json, model_used, created_at) "
            "VALUES (?, 'user', ?, '[]', '', ?)",
            (username, message, now),
        )
        conn.execute(
            "INSERT INTO agent_messages (username, role, content, tool_trace_json, model_used, created_at) "
            "VALUES (?, 'assistant', ?, ?, ?, ?)",
            (username, reply, json.dumps(trace, ensure_ascii=False), used_model, now),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "reply": reply,
        "tool_trace": trace,
        "model_used": used_model,
        "engine_mode": engine_mode,
        "active_config": {
            "runtime_engine": runtime_engine,
            "model": model_name,
            "reasoning_effort": harness_cfg["reasoning_effort"],
            "dsh_reasoning_effort": harness_cfg["dsh_reasoning_effort"],
            "speed_mode": harness_cfg["speed_mode"],
            "max_tokens": harness_cfg["max_tokens"],
            "batch_size": harness_cfg["batch_size"],
            "enabled_skills": active_skill_ids,
        },
        "created_at": now,
    }


def list_agent_history(username: str, limit: int = 30, harness_db_path: str = DEFAULT_HARNESS_DB) -> list[dict[str, Any]]:
    init_harness_db(harness_db_path)
    conn = get_harness_conn(harness_db_path)
    try:
        rows = conn.execute(
            "SELECT id, role, content, tool_trace_json, model_used, created_at "
            "FROM agent_messages WHERE username = ? ORDER BY id DESC LIMIT ?",
            (username, limit),
        ).fetchall()
        out = []
        for r in reversed(rows):
            item = dict(r)
            item["tool_trace"] = json.loads(item.pop("tool_trace_json") or "[]")
            out.append(item)
        return out
    finally:
        conn.close()
