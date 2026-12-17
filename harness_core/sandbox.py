"""
受控沙箱文件管理器（与 Deep Agents FilesystemBackend 对齐，严格拦截 ../ 路径穿越）。

受控根目录：
- exports: 自动生成的 Excel / HTML / Markdown 研报
- workspace: 运营资料、临时笔记与 Agent 沙箱工作文件
"""

import os
from datetime import datetime, timezone
from typing import Any

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def get_sandbox_roots(base_dir: str = PROJECT_ROOT) -> dict[str, str]:
    roots = {
        "exports": os.path.abspath(os.path.join(base_dir, "exports")),
        "workspace": os.path.abspath(os.path.join(base_dir, "workspace_files")),
    }
    for p in roots.values():
        os.makedirs(p, exist_ok=True)
    return roots


def resolve_safe_path(root_key: str, rel_name: str = "", base_dir: str = PROJECT_ROOT) -> str:
    roots = get_sandbox_roots(base_dir)
    if root_key not in roots:
        raise ValueError(f"非法的沙箱目录标识: {root_key}")
    root_abs = roots[root_key]
    if not rel_name:
        return root_abs

    clean = rel_name.strip().replace("\\", "/")
    if ".." in clean or clean.startswith("/") or "/" in clean or ":" in clean:
        raise ValueError("非法文件名：禁止包含路径分隔符、盘符或上级目录跳转(../)")
    target = os.path.abspath(os.path.join(root_abs, clean))
    if os.path.commonpath([root_abs, target]) != root_abs or target == root_abs:
        raise ValueError("路径越界拦截")
    return target


def list_sandbox_files(root_key: str = "exports", base_dir: str = PROJECT_ROOT) -> dict[str, Any]:
    root_abs = resolve_safe_path(root_key, "", base_dir=base_dir)
    items: list[dict[str, Any]] = []
    for fname in os.listdir(root_abs):
        full = os.path.join(root_abs, fname)
        if not os.path.isfile(full):
            continue
        st = os.stat(full)
        ext = os.path.splitext(fname)[1].lower()
        items.append(
            {
                "name": fname,
                "root": root_key,
                "size_bytes": st.st_size,
                "ext": ext,
                "previewable": ext in (".txt", ".md", ".json", ".csv", ".html", ".log"),
                "updated_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    items.sort(key=lambda x: x["updated_at"], reverse=True)
    return {"root": root_key, "count": len(items), "files": items}


def read_sandbox_file_preview(
    root_key: str, filename: str, base_dir: str = PROJECT_ROOT, max_chars: int = 12000
) -> dict[str, Any]:
    full = resolve_safe_path(root_key, filename, base_dir=base_dir)
    if not os.path.exists(full):
        raise FileNotFoundError(f"文件不存在: {filename}")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in (".txt", ".md", ".json", ".csv", ".html", ".log"):
        return {
            "name": filename,
            "previewable": False,
            "content": f"二进制文件 ({ext}) 不支持文本预览，请直接下载查看。",
        }
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        text = f.read(max_chars + 1)
    return {
        "name": filename,
        "previewable": True,
        "truncated": len(text) > max_chars,
        "content": text[:max_chars],
    }


def write_sandbox_text_file(
    root_key: str, filename: str, content: str, base_dir: str = PROJECT_ROOT
) -> dict[str, Any]:
    if root_key != "workspace":
        raise ValueError("仅允许在 workspace 目录写入文件")
    full = resolve_safe_path(root_key, filename, base_dir=base_dir)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)
    return {"ok": True, "root": root_key, "name": filename, "size_bytes": os.path.getsize(full)}


def delete_sandbox_file(root_key: str, filename: str, base_dir: str = PROJECT_ROOT) -> bool:
    full = resolve_safe_path(root_key, filename, base_dir=base_dir)
    if not os.path.exists(full):
        return False
    os.remove(full)
    return True
