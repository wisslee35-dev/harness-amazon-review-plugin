"""
标准化 SKILL.md + Tool 可插拔插件注册中心（Plugin Registry）。

核心设计：
1. 底座零硬编码任何具体业务（无 amazon / bi / mail 等业务 import）；
2. 启动时自动扫描 plugins/*/ 目录：
   - 解析标准 SKILL.md（YAML Frontmatter 元数据 + Markdown SOP 规程）
   - 动态加载 plugin.py 中的 register_plugin(context) 获取 LangChain Tools 与可选 FastAPI Router
3. 新业务接入只需在 plugins/<new_skill>/ 下提供 SKILL.md + plugin.py，无需改动任何底座代码。
"""

from __future__ import annotations

import importlib
import os
import re
from dataclasses import dataclass, field
from typing import Any, Callable

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_PLUGINS_DIR = os.path.join(PROJECT_ROOT, "plugins")


@dataclass
class SkillMetadata:
    skill_id: str
    name: str
    description: str
    category: str = "通用技能"
    version: str = "1.0.0"
    skill_md_path: str = ""
    body_markdown: str = ""
    raw_frontmatter: dict[str, Any] = field(default_factory=dict)


@dataclass
class PluginSpec:
    plugin_id: str
    name: str
    description: str
    skill: SkillMetadata
    tools: list[Any] = field(default_factory=list)
    router: Any = None
    fallback_handler: Callable[[str], dict[str, Any] | None] | None = None
    status: str = "active"


def parse_skill_md(skill_md_path: str, fallback_id: str) -> SkillMetadata:
    """解析 SKILL.md 的 YAML frontmatter 与正文规程（零外部 YAML 强依赖，兼容 PyInstaller）。"""
    with open(skill_md_path, "r", encoding="utf-8") as f:
        content = f.read()

    frontmatter: dict[str, Any] = {}
    body = content
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*\r?\n(.*)$", content, flags=re.DOTALL)
    if m:
        fm_text, body = m.group(1), m.group(2).strip()
        for line in fm_text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or ":" not in line:
                continue
            k, v = line.split(":", 1)
            frontmatter[k.strip()] = v.strip().strip('"').strip("'")

    return SkillMetadata(
        skill_id=frontmatter.get("name") or fallback_id,
        name=frontmatter.get("title") or frontmatter.get("name") or fallback_id,
        description=frontmatter.get("description") or "未填写技能说明",
        category=frontmatter.get("category") or "业务技能",
        version=frontmatter.get("version") or "1.0.0",
        skill_md_path=os.path.abspath(skill_md_path),
        body_markdown=body,
        raw_frontmatter=frontmatter,
    )


class PluginRegistry:
    """统一插件注册表：管理动态发现的所有业务 Skill 与 Tool。"""

    def __init__(self, plugins_dir: str = DEFAULT_PLUGINS_DIR) -> None:
        self.plugins_dir = os.path.abspath(plugins_dir)
        self._plugins: dict[str, PluginSpec] = {}

    def discover_and_load(self, context: dict[str, Any] | None = None) -> list[PluginSpec]:
        ctx = context or {}
        self._plugins.clear()
        if not os.path.isdir(self.plugins_dir):
            return []

        for entry in sorted(os.listdir(self.plugins_dir)):
            if entry.startswith("_") or entry.startswith("."):
                continue
            plugin_dir = os.path.join(self.plugins_dir, entry)
            if not os.path.isdir(plugin_dir):
                continue

            skill_md = os.path.join(plugin_dir, "SKILL.md")
            plugin_py = os.path.join(plugin_dir, "plugin.py")
            if not (os.path.isfile(skill_md) and os.path.isfile(plugin_py)):
                continue

            skill_meta = parse_skill_md(skill_md, fallback_id=entry)
            mod_name = f"plugins.{entry}.plugin"
            mod = importlib.import_module(mod_name)
            register_fn = getattr(mod, "register_plugin", None)
            if not callable(register_fn):
                raise RuntimeError(f"插件 {mod_name} 缺少可调用的 register_plugin(context, skill_meta) 入口")

            spec: PluginSpec = register_fn(ctx, skill_meta)
            self._plugins[spec.plugin_id] = spec

        return list(self._plugins.values())

    def list_plugins(self, enabled_skills: list[str] | None = None) -> list[PluginSpec]:
        if not enabled_skills:
            return list(self._plugins.values())
        allowed = {s.strip() for s in enabled_skills if s and s.strip()}
        if not allowed:
            return list(self._plugins.values())
        return [
            spec
            for spec in self._plugins.values()
            if spec.plugin_id in allowed or spec.plugin_id.replace("_", "-") in allowed
        ]

    def get_plugin(self, plugin_id: str) -> PluginSpec | None:
        return self._plugins.get(plugin_id)

    def get_all_tools(self, enabled_skills: list[str] | None = None) -> list[Any]:
        tools: list[Any] = []
        for spec in self.list_plugins(enabled_skills=enabled_skills):
            tools.extend(spec.tools)
        return tools

    def get_skill_directories(self, enabled_skills: list[str] | None = None) -> list[str]:
        """返回每个已启用插件的目录路径，可直接传递给 LangChain Deep Agents 或 DSH SDK。"""
        dirs: list[str] = []
        for spec in self.list_plugins(enabled_skills=enabled_skills):
            if spec.skill.skill_md_path:
                dirs.append(os.path.dirname(spec.skill.skill_md_path))
        return dirs

    def get_combined_skill_instructions(self) -> str:
        """汇总已挂载插件的 SKILL.md 规程，作为系统指令补充注入。"""
        blocks: list[str] = []
        for spec in self._plugins.values():
            blocks.append(
                f"## Skill: {spec.skill.name} ({spec.plugin_id} v{spec.skill.version})\n"
                f"用途：{spec.skill.description}\n\n"
                f"{spec.skill.body_markdown}"
            )
        return "\n\n---\n\n".join(blocks)

    def to_public_cards(self) -> list[dict[str, Any]]:
        cards: list[dict[str, Any]] = []
        for spec in self._plugins.values():
            tool_names = [getattr(t, "name", getattr(t, "__name__", str(t))) for t in spec.tools]
            cards.append(
                {
                    "skill_id": spec.plugin_id,
                    "name": spec.name,
                    "category": spec.skill.category,
                    "version": spec.skill.version,
                    "status": spec.status,
                    "description": spec.description,
                    "skill_md": os.path.relpath(spec.skill.skill_md_path, PROJECT_ROOT).replace("\\", "/"),
                    "tools": tool_names,
                }
            )
        return cards
