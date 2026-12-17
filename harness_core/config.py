"""
Harness 底座运行引擎、模型选择、推理强度、速度档位与技能开关持久化配置中心。

支持四维实时控制：
1. 模型选择（model）：覆盖 DSH SDK 官方目录模型（deepseek-flash / deepseek-v4-pro）与 API 模型（deepseek-chat / deepseek-reasoner / gpt-4o / local-rule）
2. 推理强度（reasoning_effort）：off / low / medium / high / max（自动映射至 DSH SDK 协议 reasoningEffort 枚举）
3. 速度档位（speed_mode）：fast / balanced / safe（映射至批处理大小 batch_size 与 SDK max_tokens 输出预算）
4. 技能开关（enabled_skills）：按需勾选启用插件技能（空列表表示默认启用全部已发现技能）
"""

from __future__ import annotations

import json
from typing import Any

from harness_core.db_core import DEFAULT_HARNESS_DB, get_harness_conn, init_harness_db, utc_now_iso

RUNTIME_ENGINES: dict[str, dict[str, str]] = {
    "dsh_sdk": {
        "label": "DeepSeek Harness SDK (官方 JSON-RPC stdio 底座)",
        "protocol": "json-rpc-2.0-stdio",
    },
    "deep_agents": {
        "label": "LangChain Deep Agents (纯 Python 自主编排底座)",
        "protocol": "langchain-deepagents",
    },
}

SUPPORTED_MODELS: dict[str, dict[str, str]] = {
    "gemini-4-neon": {
        "label": "Gemini 4 Neon (Google 官方 · 旗舰深度推理)",
        "provider": "google",
        "api_provider": "google",
        "preferred_engine": "dsh_sdk",
    },
    "gemini-4-hydrogen": {
        "label": "Gemini 4 Hydrogen (Google 官方 · 均衡高速)",
        "provider": "google",
        "api_provider": "google",
        "preferred_engine": "dsh_sdk",
    },
    "gemini-3.5-flash": {
        "label": "Gemini 3.5 Flash (Google 官方 · 极速多模态)",
        "provider": "google",
        "api_provider": "google",
        "preferred_engine": "dsh_sdk",
    },
    "gemini-2.5-pro": {
        "label": "Gemini 2.5 Pro (Google 官方 · 经典旗舰)",
        "provider": "google",
        "api_provider": "google",
        "preferred_engine": "dsh_sdk",
    },
    "gemini-2.5-flash": {
        "label": "Gemini 2.5 Flash (Google 官方 · 经典高性价比)",
        "provider": "google",
        "api_provider": "google",
        "preferred_engine": "dsh_sdk",
    },
    "deepseek-flash": {
        "label": "DeepSeek-V4.1-Flash (DSH SDK · 极速多模态推荐)",
        "provider": "deepseek-account",
        "api_provider": "deepseek-api-key",
        "preferred_engine": "dsh_sdk",
    },
    "deepseek-v4-pro": {
        "label": "DeepSeek-V4-Pro (DSH SDK · 旗舰深度推理)",
        "provider": "deepseek-account",
        "api_provider": "deepseek-api-key",
        "preferred_engine": "dsh_sdk",
    },
    "deepseek-chat": {
        "label": "DeepSeek Chat (V3 · 极速高性价比)",
        "provider": "deepseek-api-key",
        "api_provider": "deepseek-api-key",
        "preferred_engine": "deep_agents",
    },
    "deepseek-reasoner": {
        "label": "DeepSeek Reasoner (R1 · 深度推理)",
        "provider": "deepseek-api-key",
        "api_provider": "deepseek-api-key",
        "preferred_engine": "deep_agents",
    },
    "gpt-4o-mini": {
        "label": "GPT-4o Mini (OpenAI 轻量)",
        "provider": "OpenAI",
        "api_provider": "OpenAI",
        "preferred_engine": "deep_agents",
    },
    "gpt-4o": {
        "label": "GPT-4o (OpenAI 旗舰)",
        "provider": "OpenAI",
        "api_provider": "OpenAI",
        "preferred_engine": "deep_agents",
    },
    "local-rule": {
        "label": "Local Deterministic Engine (离线零费用确定性兜底)",
        "provider": "Local",
        "api_provider": "Local",
        "preferred_engine": "deep_agents",
    },
}

REASONING_EFFORTS: dict[str, dict[str, Any]] = {
    "off": {
        "label": "关闭 (Off · 极速直答)",
        "dsh_effort": "off",
        "temperature": 0.1,
        "prompt_hint": "关闭深度思考，直接基于工具结果输出简洁准确的结论。",
    },
    "low": {
        "label": "低 (Low · 极速省费)",
        "dsh_effort": "low",
        "temperature": 0.1,
        "prompt_hint": "保持极简快速判断，直接给出最核心结论与数据引用。",
    },
    "medium": {
        "label": "中 (Medium · 均衡推荐)",
        "dsh_effort": "high",
        "temperature": 0.2,
        "prompt_hint": "结合工具返回数据准确提炼核心洞察与归因，严禁编造任何未由工具返回的数字。",
    },
    "high": {
        "label": "高 (High · 深度归因)",
        "dsh_effort": "high",
        "temperature": 0.15,
        "prompt_hint": "深度交叉核验多工具返回结果，输出根因分析、优先级行动建议与风险提示，所有数字必须可溯源。",
    },
    "max": {
        "label": "极限 (Max · 复杂疑难)",
        "dsh_effort": "max",
        "temperature": 0.1,
        "prompt_hint": "启用最高推理预算，逐项交叉验证全部证据链与边界条件，严禁遗漏任何异常与风险点。",
    },
}

SPEED_MODES: dict[str, dict[str, Any]] = {
    "fast": {
        "label": "极速模式 (低延迟 · 批10 / 2048 tokens)",
        "batch_size": 10,
        "max_tokens": 2048,
        "timeout_sec": 45,
    },
    "balanced": {
        "label": "标准均衡 (推荐 · 批6 / 4096 tokens)",
        "batch_size": 6,
        "max_tokens": 4096,
        "timeout_sec": 75,
    },
    "safe": {
        "label": "稳健深度 (长上下文 · 批3 / 8192 tokens)",
        "batch_size": 3,
        "max_tokens": 8192,
        "timeout_sec": 120,
    },
}


def resolve_dsh_reasoning_effort(model: str, reasoning_effort: str) -> str:
    """将统一 5 档推理强度（off/low/medium/high/max）映射为目标模型在 DSH SDK 中合法的 reasoningEffort。"""
    model_meta = SUPPORTED_MODELS.get(model, {})
    provider = model_meta.get("provider", "deepseek-official")
    if provider == "google":
        if model in ("gemini-4-neon", "gemini-4-hydrogen"):
            return {
                "off": "low",
                "low": "low",
                "medium": "medium",
                "high": "high",
                "max": "xhigh",
            }.get(reasoning_effort, "high")
        if model in ("gemini-3.5-flash",):
            return {
                "off": "minimal",
                "low": "low",
                "medium": "medium",
                "high": "high",
                "max": "high",
            }.get(reasoning_effort, "high")
        # gemini-2.5-flash / gemini-2.5-pro
        return {
            "off": "off",
            "low": "low",
            "medium": "medium",
            "high": "high",
            "max": "high",
        }.get(reasoning_effort, "high")

    effort_meta = REASONING_EFFORTS.get(reasoning_effort, REASONING_EFFORTS["medium"])
    return str(effort_meta["dsh_effort"])


def _parse_skills_json(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except Exception:
        pass
    return []


def get_harness_config(db_path: str = DEFAULT_HARNESS_DB) -> dict[str, Any]:
    init_harness_db(db_path)
    conn = get_harness_conn(db_path)
    try:
        row = conn.execute(
            """
            SELECT runtime_engine, model, reasoning_effort, speed_mode,
                   enabled_skills_json, updated_by, updated_at
            FROM harness_config WHERE id = 1
            """
        ).fetchone()
        if not row:
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO harness_config (
                    id, runtime_engine, model, reasoning_effort, speed_mode,
                    enabled_skills_json, updated_by, updated_at
                )
                VALUES (1, 'deep_agents', 'deepseek-chat', 'medium', 'balanced', '[]', 'system', ?)
                """,
                (now,),
            )
            conn.commit()
            cfg: dict[str, Any] = {
                "runtime_engine": "deep_agents",
                "model": "deepseek-chat",
                "reasoning_effort": "medium",
                "speed_mode": "balanced",
                "enabled_skills": [],
                "updated_by": "system",
                "updated_at": now,
            }
        else:
            raw_dict = dict(row)
            cfg = {
                "runtime_engine": raw_dict.get("runtime_engine") or "deep_agents",
                "model": raw_dict["model"],
                "reasoning_effort": raw_dict["reasoning_effort"],
                "speed_mode": raw_dict["speed_mode"],
                "enabled_skills": _parse_skills_json(raw_dict.get("enabled_skills_json")),
                "updated_by": raw_dict["updated_by"],
                "updated_at": raw_dict["updated_at"],
            }

        effort_meta = REASONING_EFFORTS.get(cfg["reasoning_effort"], REASONING_EFFORTS["medium"])
        speed_meta = SPEED_MODES.get(cfg["speed_mode"], SPEED_MODES["balanced"])
        model_meta = SUPPORTED_MODELS.get(cfg["model"], SUPPORTED_MODELS["deepseek-chat"])

        cfg["provider"] = model_meta["provider"]
        cfg["dsh_reasoning_effort"] = resolve_dsh_reasoning_effort(cfg["model"], cfg["reasoning_effort"])
        cfg["batch_size"] = speed_meta["batch_size"]
        cfg["max_tokens"] = speed_meta["max_tokens"]
        cfg["timeout_sec"] = speed_meta["timeout_sec"]
        cfg["temperature"] = effort_meta["temperature"]
        cfg["reasoning_hint"] = effort_meta["prompt_hint"]
        cfg["options"] = {
            "runtime_engines": {k: v["label"] for k, v in RUNTIME_ENGINES.items()},
            "models": SUPPORTED_MODELS,
            "reasoning_efforts": {k: v["label"] for k, v in REASONING_EFFORTS.items()},
            "speed_modes": {k: v["label"] for k, v in SPEED_MODES.items()},
        }
        return cfg
    finally:
        conn.close()


def update_harness_config(
    model: str,
    reasoning_effort: str,
    speed_mode: str,
    updated_by: str = "admin",
    db_path: str = DEFAULT_HARNESS_DB,
    runtime_engine: str | None = None,
    enabled_skills: list[str] | None = None,
) -> dict[str, Any]:
    if model not in SUPPORTED_MODELS:
        raise ValueError(f"不支持的模型: {model}")
    if reasoning_effort not in REASONING_EFFORTS:
        raise ValueError(f"不支持的推理强度: {reasoning_effort}")
    if speed_mode not in SPEED_MODES:
        raise ValueError(f"不支持的速度档位: {speed_mode}")

    cur_cfg = get_harness_config(db_path)
    eff_engine = runtime_engine if runtime_engine is not None else cur_cfg.get("runtime_engine", "deep_agents")
    if eff_engine not in RUNTIME_ENGINES:
        raise ValueError(f"不支持的运行底座引擎: {eff_engine}")

    if enabled_skills is None:
        eff_skills = cur_cfg.get("enabled_skills", [])
    else:
        eff_skills = [str(s).strip() for s in enabled_skills if str(s).strip()]

    now = utc_now_iso()
    conn = get_harness_conn(db_path)
    try:
        conn.execute(
            """
            INSERT INTO harness_config (
                id, runtime_engine, model, reasoning_effort, speed_mode,
                enabled_skills_json, updated_by, updated_at
            )
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                runtime_engine = excluded.runtime_engine,
                model = excluded.model,
                reasoning_effort = excluded.reasoning_effort,
                speed_mode = excluded.speed_mode,
                enabled_skills_json = excluded.enabled_skills_json,
                updated_by = excluded.updated_by,
                updated_at = excluded.updated_at
            """,
            (
                eff_engine,
                model,
                reasoning_effort,
                speed_mode,
                json.dumps(eff_skills, ensure_ascii=False),
                updated_by,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return get_harness_config(db_path)
