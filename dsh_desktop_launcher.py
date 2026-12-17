"""
LAOWU AGI 无边框原生桌面工作台启动器
- 草原暮色浅色毛玻璃主题
- 零白边透明黄色奶龙头图标（桌面快捷方式 + Windows 底部任务栏原生图标 + 左上角 + 欢迎页中央）
- 基于官方 data-slot 精准替换所有鲸鱼 SVG 与品牌词
- 悬浮极简窗口控制胶囊（不遮挡右侧边栏按钮）
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

import webview

ROOT = os.path.dirname(os.path.abspath(__file__))
DSH_DIR = os.path.join(ROOT, "dsh_runtime")
DSH_CMD = os.path.join(DSH_DIR, "node_modules", ".bin", "dsh.cmd")
BG_IMAGE_PATH = os.path.join(ROOT, "assets", "laowu_agi_bg.jpg")
ICON_PNG_PATH = os.path.join(ROOT, "assets", "laowu_nailong.png")
ICON_ICO_PATH = os.path.join(ROOT, "assets", "laowu_nailong.ico")
DSH_PORT = 3080
DSH_BASE_URL = f"http://127.0.0.1:{DSH_PORT}"
WEBVIEW_PROFILE_DIR = os.path.join(ROOT, "data", "webview_profile")
LAST_URL_FILE = os.path.join(ROOT, "data", ".dsh_last_url")
APP_TITLE = "LAOWU AGI"


def _set_windows_app_id() -> None:
    """设置独立 AppUserModelID，避免任务栏归类到 Python 默认图标。"""
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("LAOWU.AGI.Desktop.v3")
    except Exception:
        pass


def _apply_windows_taskbar_icon(title: str, ico_path: str) -> None:
    """通过 Win32 WM_SETICON 将运行中窗口的底部任务栏图标与 Alt+Tab 图标替换为奶龙头 .ico。"""
    if not os.path.isfile(ico_path):
        return
    user32 = ctypes.windll.user32
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    LR_DEFAULTSIZE = 0x0040
    WM_SETICON = 0x0080
    ICON_SMALL = 0
    ICON_BIG = 1
    GCLP_HICON = -14
    GCLP_HICONSM = -34

    hicon_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 48, 48, LR_LOADFROMFILE)
    hicon_small = user32.LoadImageW(None, ico_path, IMAGE_ICON, 24, 24, LR_LOADFROMFILE)
    if not hicon_big:
        hicon_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
    if not hicon_small:
        hicon_small = hicon_big
    if not hicon_big:
        return

    # 等待原生 HWND 创建完成后持续绑定，确保 WinForms 初始化后不被覆盖
    for _ in range(30):
        hwnd = user32.FindWindowW(None, title)
        if hwnd:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
            try:
                user32.SetClassLongPtrW(hwnd, GCLP_HICON, hicon_big)
                user32.SetClassLongPtrW(hwnd, GCLP_HICONSM, hicon_small)
            except Exception:
                pass
            # 同时尝试设置 WinForms 原生 Form.Icon（若底层为 pythonnet）
            time.sleep(0.35)
        else:
            time.sleep(0.2)


def _apply_winforms_icon(window: webview.Window, ico_path: str) -> None:
    """直接为 WinForms 原生 Form 设置 .Icon，彻底替换 Windows 底部任务栏默认红黄蓝方块图标。"""
    if not os.path.isfile(ico_path):
        return
    try:
        import System
        import System.Drawing

        form = getattr(window, "native", None)
        if form is not None:
            def _set() -> None:
                form.Icon = System.Drawing.Icon(ico_path)
                form.ShowIcon = True

            if getattr(form, "InvokeRequired", False):
                form.Invoke(System.Action(_set))
            else:
                _set()
    except Exception:
        pass
    _apply_windows_taskbar_icon(APP_TITLE, ico_path)


class WindowApi:
    """暴露给无边框窗口控制按钮的原生 API。"""

    def __init__(self) -> None:
        self._window: webview.Window | None = None
        self._maximized = False

    def bind(self, window: webview.Window) -> None:
        self._window = window

    def minimize(self) -> None:
        if self._window:
            self._window.minimize()

    def toggle_maximize(self) -> None:
        if not self._window:
            return
        if self._maximized:
            self._window.restore()
            self._maximized = False
        else:
            self._window.maximize()
            self._maximized = True

    def close(self) -> None:
        if self._window:
            self._window.destroy()


def _is_ready(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=1.0) as resp:
            return resp.status < 500
    except Exception:
        return False


def _load_data_uri(path: str, mime: str) -> str:
    if not os.path.isfile(path):
        return ""
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _build_theme_injection_js() -> str:
    bg_uri = _load_data_uri(BG_IMAGE_PATH, "image/jpeg")
    icon_uri = _load_data_uri(ICON_PNG_PATH, "image/png")
    bg_css = (
        f"background-image: linear-gradient(180deg, rgba(252, 254, 251, 0.56) 0%, rgba(247, 251, 246, 0.44) 55%, rgba(236, 245, 237, 0.54) 100%), url('{bg_uri}');"
        if bg_uri
        else "background: linear-gradient(135deg, #f3f8f4 0%, #eaf3ec 100%);"
    )

    css = f"""
/* ========== LAOWU AGI · 草原暮色浅色毛玻璃主题 ========== */
:root,
body,
body[data-ds-dark-theme] {{
  color-scheme: light !important;
  color: #18281f !important;
  --dsw-alias-bg-base: transparent !important;
  --dsw-alias-bg-layer-1: rgba(255, 255, 255, 0.78) !important;
  --dsw-alias-bg-layer-2: rgba(250, 253, 249, 0.86) !important;
  --dsw-alias-bg-layer-3: rgba(242, 248, 243, 0.92) !important;
  --dsw-alias-bg-overlay: rgba(255, 255, 255, 0.96) !important;
  --dsw-alias-border-l1: rgba(31, 68, 47, 0.12) !important;
  --dsw-alias-border-l2: rgba(31, 68, 47, 0.18) !important;
  --dsw-alias-border-l2-darkmode-thin: rgba(31, 68, 47, 0.16) !important;
  --dsw-alias-border-l3: rgba(45, 106, 79, 0.34) !important;
  --dsw-alias-brand-primary: #2d6a4f !important;
  --dsw-alias-brand-text: #18281f !important;
  --dsw-alias-button-elevated-fill: rgba(255, 255, 255, 0.88) !important;
  --dsw-alias-button-floating-fill: rgba(255, 255, 255, 0.94) !important;
  --dsw-alias-button-floating-hover: rgba(235, 245, 238, 0.98) !important;
  --dsw-alias-button-info-fill: #2d6a4f !important;
  --dsw-alias-button-info-hover: #1f513b !important;
  --dsw-alias-interactive-bg-active: rgba(45, 106, 79, 0.15) !important;
  --dsw-alias-interactive-bg-hover: rgba(45, 106, 79, 0.08) !important;
  --dsw-alias-interactive-bg-hover-solid: #e4f0e8 !important;
  --dsw-alias-label-primary: #17271e !important;
  --dsw-alias-label-primary-bluish: #1d3528 !important;
  --dsw-alias-label-secondary: #3f5748 !important;
  --dsw-alias-label-tertiary: #5d7466 !important;
  --dsw-alias-label-caption: #768b7e !important;
  --dsw-alias-state-business-primary: #2d6a4f !important;
  --dsw-alias-state-business-tertiary: #e3f0e7 !important;
  --dsw-specific-input-major: rgba(255, 255, 255, 0.88) !important;
  --dsw-specific-menu: rgba(255, 255, 255, 0.96) !important;
  --dsw-specific-selector: rgba(244, 249, 245, 0.94) !important;
  --dsw-specific-sidebar-fill: rgba(250, 253, 250, 0.80) !important;
  --dsw-alias-markdown-code-block: rgba(244, 248, 245, 0.92) !important;
}}

body {{
  {bg_css}
  background-size: cover !important;
  background-position: center center !important;
  background-attachment: fixed !important;
  background-repeat: no-repeat !important;
}}

/* 顶部隐形拖拽区 */
#laowu-drag-strip {{
  position: fixed !important;
  top: 0 !important;
  left: 260px !important;
  right: 175px !important;
  height: 18px !important;
  z-index: 99998 !important;
  background: transparent !important;
}}

/* 顶部正中央灵动岛窗口控制胶囊（绝不遮挡左/右任何页面按钮） */
#laowu-win-controls {{
  position: fixed !important;
  top: 6px !important;
  left: 50% !important;
  transform: translateX(-50%) !important;
  height: 26px !important;
  width: auto !important;
  z-index: 99999 !important;
  display: inline-flex !important;
  align-items: center !important;
  gap: 2px !important;
  padding: 2px 6px !important;
  border-radius: 999px !important;
  background: rgba(255, 255, 255, 0.80) !important;
  border: 1px solid rgba(31, 68, 47, 0.14) !important;
  box-shadow: 0 2px 10px rgba(15, 23, 42, 0.08) !important;
}}
.laowu-win-btn {{
  width: 28px !important;
  height: 22px !important;
  border: none !important;
  border-radius: 999px !important;
  background: transparent !important;
  color: #365041 !important;
  font-size: 12px !important;
  line-height: 22px !important;
  cursor: pointer !important;
  display: inline-flex !important;
  align-items: center !important;
  justify-content: center !important;
}}
.laowu-win-btn:hover {{ background: rgba(45, 106, 79, 0.14) !important; color: #12261b !important; }}
.laowu-win-btn.close:hover {{ background: #ef4444 !important; color: #ffffff !important; }}

/* 侧边栏通透浅色毛玻璃 */
[data-pane="sidebar"],
[class*="sidebarCol"],
aside {{
  background: rgba(252, 254, 252, 0.82) !important;
  backdrop-filter: blur(14px) !important;
  -webkit-backdrop-filter: blur(14px) !important;
  border-right: 1px solid rgba(31, 68, 47, 0.12) !important;
}}

main, [data-phase], [data-chat-flow] {{
  background: transparent !important;
}}

/* 强制隐藏所有官方鲸鱼插槽内的原始 SVG（CSS 级瞬时兜底，杜绝闪烁） */
[data-slot="sidebar.brand.mark"] svg,
[data-slot="sidebar.brand.name"] svg,
[data-slot="conversation.hero.brand.mark"] svg {{
  display: none !important;
}}

.laowu-nailong-mark {{
  width: 30px !important;
  height: 30px !important;
  object-fit: contain !important;
  display: inline-block !important;
  vertical-align: middle !important;
  filter: drop-shadow(0 2px 4px rgba(180, 83, 9, 0.22)) !important;
}}
.laowu-nailong-hero {{
  width: 46px !important;
  height: 46px !important;
  object-fit: contain !important;
  display: inline-block !important;
  vertical-align: middle !important;
  filter: drop-shadow(0 4px 10px rgba(180, 83, 9, 0.26)) !important;
}}
.laowu-brand-name-wrap {{
  display: inline-flex !important;
  align-items: center !important;
  gap: 7px !important;
  user-select: none !important;
}}
.laowu-brand-text {{
  font-size: 16px !important;
  font-weight: 800 !important;
  letter-spacing: 0.7px !important;
  color: #163023 !important;
  font-family: "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif !important;
}}
.laowu-brand-badge {{
  font-size: 10px !important;
  font-weight: 700 !important;
  padding: 1px 6px !important;
  border-radius: 6px !important;
  background: rgba(245, 158, 11, 0.18) !important;
  color: #b45309 !important;
  border: 1px solid rgba(245, 158, 11, 0.36) !important;
}}

/* 插件页：LAOWU 自研跨境业务插件展示卡片区 */
#laowu-custom-plugins-panel {{
  margin: 14px 0 18px 0;
  padding: 16px 18px;
  border-radius: 14px;
  background: rgba(255, 255, 255, 0.86);
  border: 1px solid rgba(45, 106, 79, 0.22);
  box-shadow: 0 6px 20px rgba(15, 23, 42, 0.05);
}}
.laowu-psec-head {{
  display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 12px;
}}
.laowu-psec-title {{
  font-size: 14px; font-weight: 700; color: #163023;
  display: flex; align-items: center; gap: 8px;
}}
.laowu-psec-sub {{
  font-size: 11.5px; color: #5d7466;
}}
.laowu-pcard {{
  display: flex; align-items: flex-start; justify-content: space-between; gap: 14px;
  padding: 12px 14px; border-radius: 11px;
  background: rgba(246, 251, 247, 0.92);
  border: 1px solid rgba(31, 68, 47, 0.12);
  margin-bottom: 10px;
}}
.laowu-pcard:last-child {{ margin-bottom: 0; }}
.laowu-pcard-name {{
  font-size: 13.5px; font-weight: 700; color: #163023;
  display: flex; align-items: center; gap: 8px;
}}
.laowu-online-pill {{
  font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 999px;
  background: #dcfce7; color: #15803d; border: 1px solid #bbf7d0;
}}
.laowu-pcard-desc {{
  font-size: 12px; color: #475569; margin: 4px 0 8px 0; line-height: 1.5;
}}
.laowu-tool-tags {{
  display: flex; flex-wrap: wrap; gap: 5px;
}}
.laowu-tool-tag {{
  font-size: 10.5px; padding: 2px 7px; border-radius: 6px;
  background: rgba(45, 106, 79, 0.10); color: #1f513b;
  font-family: Consolas, monospace;
}}
.laowu-copy-btn {{
  flex-shrink: 0; padding: 6px 11px; border-radius: 8px;
  border: 1px solid rgba(45, 106, 79, 0.28); background: #ffffff;
  color: #1f513b; font-size: 11.5px; font-weight: 600; cursor: pointer;
}}
.laowu-copy-btn:hover {{ background: #2d6a4f; color: #ffffff; }}
"""

    js = f"""
(function() {{
  if (window.__laowuAgiInstalled) return;
  window.__laowuAgiInstalled = true;

  const styleId = "laowu-agi-theme-style";
  let styleEl = document.getElementById(styleId);
  if (!styleEl) {{
    styleEl = document.createElement("style");
    styleEl.id = styleId;
    document.head.appendChild(styleEl);
  }}
  styleEl.textContent = {json.dumps(css, ensure_ascii=False)};

  const ICON_URI = {json.dumps(icon_uri, ensure_ascii=False)};
  if (ICON_URI) {{
    let fav = document.querySelector("link[rel~='icon']");
    if (!fav) {{
      fav = document.createElement("link");
      fav.rel = "icon";
      document.head.appendChild(fav);
    }}
    fav.href = ICON_URI;
  }}

  const ensureControls = () => {{
    if (!document.getElementById("laowu-drag-strip")) {{
      const strip = document.createElement("div");
      strip.id = "laowu-drag-strip";
      strip.className = "pywebview-drag-region";
      document.body.appendChild(strip);
    }}
    if (!document.getElementById("laowu-win-controls")) {{
      const ctrl = document.createElement("div");
      ctrl.id = "laowu-win-controls";
      ctrl.innerHTML = `
        <button class="laowu-win-btn" title="最小化" onclick="window.pywebview && window.pywebview.api.minimize()">&#8211;</button>
        <button class="laowu-win-btn" title="最大化/还原" onclick="window.pywebview && window.pywebview.api.toggle_maximize()">&#9633;</button>
        <button class="laowu-win-btn close" title="关闭" onclick="window.pywebview && window.pywebview.api.close()">&#10005;</button>
      `;
      document.body.appendChild(ctrl);
    }}
  }};

  const enforceLight = () => {{
    if (document.body && document.body.hasAttribute("data-ds-dark-theme")) {{
      document.body.removeAttribute("data-ds-dark-theme");
    }}
    if (document.title !== "LAOWU AGI") {{
      document.title = "LAOWU AGI";
    }}
  }};

  // 精准接管官方三个语义插槽：零遗漏、零鲸鱼！
  const replaceBrandSlots = () => {{
    // 1. 左上角鲸鱼插槽 -> 透明奶龙头
    document.querySelectorAll('[data-slot="sidebar.brand.mark"]').forEach(slot => {{
      if (slot.querySelector(".laowu-nailong-mark")) return;
      if (ICON_URI) {{
        const img = document.createElement("img");
        img.className = "laowu-nailong-mark";
        img.src = ICON_URI;
        img.alt = "奶龙";
        slot.appendChild(img);
      }}
    }});

    // 2. 左上角文字 Logo 插槽 -> LAOWU AGI
    document.querySelectorAll('[data-slot="sidebar.brand.name"]').forEach(slot => {{
      if (slot.querySelector(".laowu-brand-name-wrap")) return;
      const wrap = document.createElement("span");
      wrap.className = "laowu-brand-name-wrap";
      wrap.innerHTML = '<span class="laowu-brand-text">LAOWU AGI</span><span class="laowu-brand-badge">PRO</span>';
      slot.appendChild(wrap);
    }});

    // 3. 欢迎页正中央鲸鱼插槽 -> 大透明奶龙头
    document.querySelectorAll('[data-slot="conversation.hero.brand.mark"]').forEach(slot => {{
      if (slot.querySelector(".laowu-nailong-hero")) return;
      if (ICON_URI) {{
        const img = document.createElement("img");
        img.className = "laowu-nailong-hero";
        img.src = ICON_URI;
        img.alt = "奶龙";
        slot.appendChild(img);
      }}
    }});
  }};

  const BRAND_RE = /DeepSeek\\s*Harness|DeepSeek|deepseek\\s*HARNESS|deepseek/gi;
  const SKIP_TAGS = new Set(["SCRIPT", "STYLE", "TEXTAREA", "INPUT", "CODE", "PRE"]);

  const scrubTextNodes = (root) => {{
    if (!root) return;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {{
      const p = node.parentElement;
      if (!p || SKIP_TAGS.has(p.tagName) || p.closest("#laowu-win-controls")) continue;
      if (p.closest("[data-chat-flow]")) continue;
      const val = node.nodeValue;
      if (!val) continue;
      if (val.includes("探索未至之境")) {{
        node.nodeValue = val.replace(/探索未至之境/g, "奶龙奶龙奶龙");
        continue;
      }}
      if (BRAND_RE.test(val)) {{
        BRAND_RE.lastIndex = 0;
        node.nodeValue = val.replace(BRAND_RE, "LAOWU AGI");
      }}
      if (val.trim().toUpperCase() === "HARNESS") {{
        node.nodeValue = "AGI";
      }}
    }}
  }};

  // 4. 在左侧「插件」页面自动渲染 LAOWU 自研跨境业务插件卡片（与 MCP 实时挂载保持一致）
  const LAOWU_CUSTOM_PLUGINS = [
    {{
      id: "amazon-review",
      name: "Amazon 评论双引擎洞察插件",
      version: "v3.0",
      desc: "已入库 8 个真实竞品 1,825 条评论 · Playwright 三级防风控降级（L1->L2->L3）+ Chrome MV3 8015 回传 + 统计学分层加权纠偏 + Excel/HTML/MD 导出。",
      tools: ["crawl_amazon_product_reviews", "list_amazon_products", "get_stratified_review_insights", "search_amazon_reviews", "export_amazon_report", "check_rate_limit_pool", "inspect_fallback_scheduler_plan", "list_sandbox_reports"],
      prompt: "分析 B0CJVNGMFL（797 条评论）的分层加权纠偏均星和 1-2 星核心差评痛点，并附 3 条差评原文"
    }},
    {{
      id: "ops-bi",
      name: "跨境 AI 经营问数与异常巡检插件",
      version: "v2.0",
      desc: "只读 SQLite 经营宽表（mode=ro + query_only）+ 11 项确定性 Text-to-Tool + 28 天滚动中位数异常雷达 + 0.7/0.3 SOP 混合检索 + openpyxl 动态公式生表。",
      tools: ["bi_scan_business_anomalies", "bi_search_ops_sop", "bi_generate_excel_report", "bi_get_sales_summary", "bi_compare_sites_performance", "bi_get_supply_chain_inventory", "bi_get_sku_ranking", "bi_get_daily_trend", "bi_get_ad_efficiency_breakdown", "bi_get_refund_loss_diagnosis", "bi_list_sites_and_skus"],
      prompt: "请用 ops-bi 运行 28 天滚动中位数异常雷达扫描全站异动，检索 SOP 给出处置建议，并生成一份带动态公式的近 7 天 Excel 报表"
    }},
    {{
      id: "mail-support",
      name: "多语种跨境 AI 邮件客服与工单草稿插件",
      version: "v2.0",
      desc: "五段式 RAG 自动起草 · 英文系统注入块剥离防语种误判 + 店铺/品类硬隔离向量知识库 + HEIC转JPEG/SHA256去重/PDF单号抽取 + 置信度分级转人工 + 零凭证审发台 + IMAP常驻池与单店指数退避熔断。",
      tools: ["mail_run_polling_and_draft", "mail_list_stores_health", "mail_list_drafts", "mail_review_draft", "mail_detect_language_clean", "mail_search_isolated_kb", "mail_upsert_kb_article", "mail_inspect_media_cache", "mail_simulate_store_failure", "mail_reset_store_circuit"],
      prompt: "请用 mail-support 查看各站点邮箱健康度（确认零主凭证暴露），执行一轮五段式 RAG 拉信起草，并汇报德语防误判、重复图哈希去重、视频强制转人工与 PDF 订单抽取结果"
    }}
  ];

  const ensureCustomPluginsInPluginsPage = () => {{
    // 仅在右侧主内容区（left > 240）精准查找“内置插件配置”标题节点
    const builtinHeading = Array.from(document.querySelectorAll("h1, h2, h3, div, span")).find(el => {{
      const t = (el.textContent || "").trim();
      if (t !== "内置插件配置") return false;
      const r = el.getBoundingClientRect();
      return r.left > 240 && r.width > 40 && r.height > 0 && r.height < 60 && el.children.length === 0;
    }});

    const existing = document.getElementById("laowu-custom-plugins-panel");
    if (!builtinHeading) {{
      if (existing) existing.remove();
      return;
    }}
    if (existing) return;

    // 向上找到“内置插件配置”所属的区块容器（宽度 > 400px），直接插在它正上方！
    let targetSection = builtinHeading.parentElement;
    while (targetSection && targetSection.parentElement && targetSection.getBoundingClientRect().width < 420) {{
      targetSection = targetSection.parentElement;
    }}
    if (!targetSection || !targetSection.parentElement) return;

    const panel = document.createElement("div");
    panel.id = "laowu-custom-plugins-panel";
    const cardsHtml = LAOWU_CUSTOM_PLUGINS.map(p => `
      <div class="laowu-pcard">
        <div style="flex:1;min-width:0">
          <div class="laowu-pcard-name">
            <span>🧩 ${{p.name}}</span>
            <span style="font-size:11px;color:#5d7466">${{p.version}}</span>
            <span class="laowu-online-pill">● MCP 运行中 (${{p.tools.length}} 工具)</span>
          </div>
          <div class="laowu-pcard-desc">${{p.desc}}</div>
          <div class="laowu-tool-tags">${{p.tools.map(t => `<span class="laowu-tool-tag">${{t}}</span>`).join("")}}</div>
        </div>
        <button class="laowu-copy-btn" data-prompt="${{p.prompt.replace(/"/g, '&quot;')}}">复制调用指令</button>
      </div>
    `).join("");

    const totalTools = LAOWU_CUSTOM_PLUGINS.reduce((acc, p) => acc + p.tools.length, 0);
    panel.innerHTML = `
      <div class="laowu-psec-head">
        <div class="laowu-psec-title">⚡ LAOWU 自研跨境业务插件（已通过 MCP 接入对话）</div>
        <div class="laowu-psec-sub">共 ${{LAOWU_CUSTOM_PLUGINS.length}} 个业务插件 · ${{totalTools}} 项确定性 Tool</div>
      </div>
      ${{cardsHtml}}
    `;
    panel.querySelectorAll(".laowu-copy-btn").forEach(btn => {{
      btn.addEventListener("click", () => {{
        const txt = btn.getAttribute("data-prompt") || "";
        navigator.clipboard && navigator.clipboard.writeText(txt).catch(() => {{}});
        const old = btn.textContent;
        btn.textContent = "已复制 ✓ 去对话粘贴";
        setTimeout(() => btn.textContent = old, 2200);
      }});
    }});

    targetSection.insertAdjacentElement("beforebegin", panel);
  }};

  const applyAll = () => {{
    ensureControls();
    enforceLight();
    replaceBrandSlots();
    scrubTextNodes(document.body);
    ensureCustomPluginsInPluginsPage();
  }};

  applyAll();
  const mo = new MutationObserver(() => applyAll());
  mo.observe(document.documentElement, {{ childList: true, subtree: true, attributes: true, attributeFilter: ["data-ds-dark-theme"] }});
  setInterval(applyAll, 600);
}})();
"""
    return js


def _kill_process_tree(proc: subprocess.Popen | None) -> None:
    """Windows 下通过 taskkill /F /T 清理 dsh.cmd 及其派生的 node.exe 整个进程树，不留孤儿进程。"""
    if proc is None:
        return
    try:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            timeout=5,
        )
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


def _start_dsh_and_capture_url() -> tuple[subprocess.Popen | None, str]:
    os.makedirs(os.path.dirname(LAST_URL_FILE), exist_ok=True)
    if _is_ready(DSH_BASE_URL):
        if os.path.isfile(LAST_URL_FILE):
            try:
                saved = open(LAST_URL_FILE, "r", encoding="utf-8").read().strip()
                if saved.startswith(DSH_BASE_URL):
                    return None, saved
            except Exception:
                pass
        return None, DSH_BASE_URL

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        [DSH_CMD, "web", "--host", "127.0.0.1", "--port", str(DSH_PORT), "--no-open"],
        cwd=DSH_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )

    found_url = [DSH_BASE_URL]
    ready_event = threading.Event()

    def _reader() -> None:
        if not proc.stdout:
            return
        for line in proc.stdout:
            m = re.search(r"(http://127\.0\.0\.1:\d+/\?token=[^\s]+)", line)
            if m:
                found_url[0] = m.group(1).strip()
                try:
                    with open(LAST_URL_FILE, "w", encoding="utf-8") as f:
                        f.write(found_url[0])
                except Exception:
                    pass
                ready_event.set()

    threading.Thread(target=_reader, daemon=True).start()
    ready_event.wait(timeout=20.0)

    deadline = time.time() + 10.0
    while time.time() < deadline and not _is_ready(DSH_BASE_URL):
        time.sleep(0.2)

    return proc, found_url[0]


def main() -> None:
    _set_windows_app_id()
    os.makedirs(WEBVIEW_PROFILE_DIR, exist_ok=True)
    proc, target_url = _start_dsh_and_capture_url()
    theme_js = _build_theme_injection_js()
    api = WindowApi()

    window = webview.create_window(
        title=APP_TITLE,
        url=target_url,
        width=1380,
        height=880,
        min_size=(1080, 700),
        frameless=True,
        easy_drag=False,
        js_api=api,
        background_color="#eef4ef",
    )
    api.bind(window)

    def _on_loaded() -> None:
        try:
            window.evaluate_js(theme_js)
        except Exception:
            pass

    def _on_shown() -> None:
        threading.Thread(target=_apply_winforms_icon, args=(window, ICON_ICO_PATH), daemon=True).start()

    window.events.loaded += _on_loaded
    window.events.shown += _on_shown

    try:
        webview.start(
            icon=ICON_ICO_PATH,
            private_mode=False,
            storage_path=WEBVIEW_PROFILE_DIR,
        )
    finally:
        _kill_process_tree(proc)


if __name__ == "__main__":
    main()
