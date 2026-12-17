# HANDOFF.md · 吴嘉成简历项目实操验证与 LAOWU AGI 交接总览

> **交接日期**：2026-12-15  
> **工作目录**：`f:\简历项目验证`  
> **虚拟环境**：`f:\简历项目验证\.venv`（Python 3.12.13，由 `uv` 创建）  
> **全仓自动化验收**：`.venv\Scripts\python.exe -m pytest -v` → **52/52 PASS**（工作台 13/13 + Deep Agents & 三级降级 7/7 + 项目二 ops-bi 9/9 + 项目三 mail-support 13/13 + 官方 DSH SDK & Google Gemini 接入 10/10）

---

## 一、核心背景与整体架构全景

本项目针对简历《吴嘉成 · 跨境电商 AI 应用工程师》进行**逐项代码级验证、去假壳重构与面试实操准备**。

当前工作区同时沉淀了两套互补形态，均共享同一套确定性业务引擎与数据资产：

1. **纯 Python 真 Harness 底座 + 官方 DSH SDK 双内核（`harness_core/` + `harness_sdk.py` + `plugins/*/`）** —— **面试代码深挖主力**
   - 彻底替换了此前 WorkBuddy 遗留的关键词 `if/else` 假壳，支持 **`dsh_sdk`**（官方 `@deepseek-ai/dsh --profile sdk` JSON-RPC 2.0 stdio 协议）与 **`deep_agents`**（`deepagents==0.7.49` + `FilesystemBackend(virtual_mode=True)` + `SkillsMiddleware`）双内核自由切换；
   - **四维实时控制**：底座配置、桌面端弹窗与 Python SDK（`HarnessSDKClient`）统一支持 **模型选择**（Google 官方 `gemini-4-neon` / `gemini-4-hydrogen` / `gemini-3.5-flash` / `gemini-2.5-pro` / `gemini-2.5-flash` + DeepSeek `deepseek-flash` / `deepseek-v4-pro` / `deepseek-chat` / `deepseek-reasoner` + `gpt-4o` / `local-rule`）、**推理强度**（`off/low/medium/high/max` 自动按提供方映射至合法 `reasoningEffort`，如 Gemini 4 映射 `max -> xhigh`）、**速度档位**（`fast/balanced/safe` 映射 `maxTokens` 与 `batch_size`）与 **技能开关**（`enabled_skills` 动态裁剪 `SKILL.md` 与 `--patch` MCP Server）；
   - **底座零业务硬编码**：`harness_core/` 下无任何具体业务 `import`，启动时由 `PluginRegistry` 自动扫描 `plugins/*/SKILL.md` 与 `plugin.py` 热挂载工具与 REST 路由，并按约定自动发现对应 `mcp_<dir>.py` 注入 DSH SDK；
   - 独立启动入口：`desktop_app.py`（无黑框原生窗口，默认端口 `8015`，与 Chrome MV3 插件零配置直连），快捷方式：`f:\简历项目验证\跨境AI_Harness工作台.lnk`。

2. **LAOWU AGI 定制桌面工作台（`dsh_desktop_launcher.py` + `dsh_runtime/`）** —— **日常使用与类商业客户端展示**
   - 基于官方开源 **`@deepseek-ai/dsh@0.3.0-rc.2`** 本地运行（端口 `3080`），已通过 `pywebview` 封装为无黑框原生桌面端；
   - **桌面快捷方式**：`C:\Users\84382\Desktop\LAOWU AGI.lnk`（与项目根目录 `LAOWU AGI.lnk` 同步）；
   - **视觉与品牌定制**：
     - 草原暮色浅色毛玻璃主题（背景图 `assets/laowu_agi_bg.jpg`）；
     - 用户指定正版呆萌奶龙透明抠图（`assets/laowu_nailong.png` / `assets/laowu_nailong.ico`），已同步绑定至桌面快捷方式、WinForms/Win32 任务栏图标、左上角 `LAOWU AGI PRO`、欢迎页中央「奶龙奶龙奶龙」；
     - 窗口控制胶囊移至顶部正中央灵动岛（不遮挡左右任何页面按钮）；
     - WebView2 开启 `private_mode=False` + `data/webview_profile` 持久化，关窗使用 `taskkill /F /T` 彻底清理进程树并缓存 `?token=` URL，杜绝二次打开重复提示「连接到此 Host」；
     - 在左侧「插件」页右侧主内容区（「内置插件配置」正上方）注入 **「⚡ LAOWU 自研跨境业务插件」** 卡片展示区。
   - **已挂载的官方 stdio MCP 服务**（配置文件：`C:\Users\84382\.dsh\profiles\web\cordis.patch.yml`，原配置备份在 `cordis.patch.yml.bak-laowu`）：
     - `amazon-review` → `F:/简历项目验证/mcp_amazon_review.py`（8 项工具）
     - `ops-bi` → `F:/简历项目验证/mcp_ops_bi.py`（11 项工具）
     - `mail-support` → `F:/简历项目验证/mcp_mail_support.py`（10 项工具）
     - `playwright` → 保留用户原有配置

---

## 二、已完成验证的项目模块明细

### ✅ 项目一：跨境 AI Harness 底座与 Amazon 评论双引擎洞察平台（v3.0）

- **代码目录**：`harness_core/`、`plugins/amazon_review/`、`chrome_extension/`、`mcp_amazon_review.py`
- **真实数据资产**：`data/amazon_reviews.db` 已合并原目录最新 Chrome 深采数据，共 **8 个真实竞品、1,825 条去重评论**：
  - `B0CJVNGMFL` (DE): **797 条**（已完成 DeepSeek 抽取）
  - `B0GDFC6T4M` (DE): **493 条**（太阳灯串，突破 100 条截断覆盖率 72.5%）
  - `B0CCXDC51S` (DE): **188 条**（女装蝙蝠袖上衣）
  - `B0851KK4B5` (DE): **163 条**（已完成 DeepSeek 抽取）
  - `B0H5HLSNLH` (DE): **111 条**
  - `B0HF3BLLH2` (DE): **46 条**
  - `B0F17TWBS1` (FR): **14 条**、`B0CJ2RRPJQ` (FR): **13 条**
- **关键实测验证结果**：
  1. **真 DeepSeek + Deep Agents 自主编排实测通过**：发出链接爬取指令后，模型自主执行 `read_file('/plugins/amazon_review/SKILL.md')` → `crawl_amazon_product_reviews('https://www.amazon.de/dp/B0CCXDC51S')`；
  2. **真 Playwright 三级降级实测通过**：L1 直连命中德国站真实 `login_wall` → 自动触发 180s 冷却 → 无缝切换 `L2_PUBLIC_ROTATED`（带德国邮编 `10115`），全程 **29.261s** 抓回 14 条公开评论并自动幂等入库与分层加权纠偏（原始 `3.95★` → 纠偏 `4.20★`）；
  3. **双引擎直连闭环**：`POST /api/ingest` 与 `POST /api/scheduler/report-limit` 已在 `8015` 端口与现有 Chrome MV3 插件零配置对齐；
  4. **单测全绿**：`tests/test_harness_and_workbench.py`（13/13）+ `tests/test_deep_agents_fallback.py`（7/7），含 RBAC 403、PBKDF2-SHA256、防 `../` 路径穿越、AST 时区护栏（严禁裸 `datetime.now()` / `date.today()`）、零密钥泄露。

---

### ✅ 项目二：跨境 AI 经营问数与异常巡检模块（`ops-bi`）

- **代码目录**：`plugins/ops_bi/`、`mcp_ops_bi.py`、`tests/test_ops_bi_plugin.py`
- **数据资产**：`data/ecommerce_dw.db`（脱敏 4 表宽表：`products` 6 行、`daily_sales` 630 行、`warehouse_inventory` 18 行、`purchase_orders` 6 行）+ `data/company_sop.md`（4 章运营与供应链制度手册）
- **关键实测验证结果**：
  1. **零改动底座热挂载**：未改动 `harness_core/` 一行代码，底座自动发现 `ops-bi` 并汇总 19 项确定性 Tool；
  2. **双重只读锁**：SQLite URI `mode=ro` + `PRAGMA query_only = ON`，单测验证 `DELETE`/`CREATE TABLE` 物理拦截；
  3. **11 项确定性 Text-to-Tool**：销售汇总、SKU 排行、日级趋势、多站点对比、高 ACOS 诊断、退货亏损诊断、供应链库存穿透（自动剔除工厂直发重复单与 >120 天老单）、28 天滚动中位数异常雷达、0.7 BM25 + 0.3 向量混合检索 SOP、AI 出设计 + `openpyxl` 原生公式生表；
  4. **防幻觉护栏**：`verify_excel_totals` 校验原生 `=SUM`/`=IF` 动态公式 0 偏差；`audit_numbers` 拦截未调工具编数与篡改数字（**面试加分真踩坑**：Ground Truth 必须动态汇聚当轮 LangGraph 全部 `ToolMessage`，含 SOP 检索返回的阈值数字如 `12%~18%`/`25%`，否则会误杀合规引用）；
  5. **真 DeepSeek 端到端实测通过**：自主 8 步连招调用异常雷达、SOP 检索、汇总、广告/退货诊断与日级趋势，精准检出 DE 空调 ACOS `48.0%` + 毛利 `-367.15`、UK 护颈枕退货率 `21.98%`、US 床垫销量骤降 `65.3%`；
  6. **领星 ERP 接入架构已理清**：有 OpenAPI 走服务端定时只读 ETL 落本地数仓（防限流 + 零凭证暴露）；无 OpenAPI 走领星导出 Excel 列名映射自动入库，或结合影刀 RPA 定时拉表。

---

### ✅ 项目三：多语种跨境 AI 邮件客服与工单草稿模块（`mail-support`）

- **代码目录**：`plugins/mail_support/`、`mcp_mail_support.py`、`tests/test_mail_support_plugin.py`
- **数据资产**：`data/mail_support.db`（7 张核心表：`store_mailboxes` 欧美 3 站点、`erp_orders`、`kb_articles`、`inbound_emails` 5 封高难度跨境邮件、`media_cache`、`email_drafts`、`review_audit_log`）
- **关键审计升级与实测验证结果**：
  1. **零改动底座热挂载**：未改动 `harness_core/` 一行代码，底座自动发现三大业务插件（`amazon_review` + `ops-bi` + `mail-support`），合计 **29 项确定性 Tool**，并通过全仓 AST 时区护栏（全部改为 UTC 时区感知时间，修复原参考码裸 `datetime.now()` 隐患）；
  2. **英文系统注入块剥离防语种误判**：先剥离 Shopify/Amazon Metadata、SLA 尾注与 HTML 噪声再判语种，德语/法语短邮件 100% 精准识别；
  3. **店铺 + 品类硬隔离向量知识库**：在存储/查询预过滤层强制绑定 `store_id + category`（UK 移动空调 24 个月质保绝不串台 DE/US 床垫 120 晚试睡），支持可插拔 `ChromaDB + bge-m3` 编码器插槽与离线 0.7 BM25 + 0.3 余弦向量兜底，支持在线热更新立即生效；
  4. **多模态附件管道升级**：环境已实装 `pypdf==7.4.0` 与 `pillow-heif==1.9.0`，支持真实二进制图片 Pillow 清晰度检测（**面试真踩坑**：`ImageFilter.FIND_EDGES` 需裁除 2px 卷积边界伪影，否则纯色/模糊图会产生虚假高标准差）+ HEIC/PNG→JPEG 标准化 + SHA-256 内容哈希去重缓存 + 真实二进制 PDF（`pypdf` + `FlateDecode` 流解析双保险）订单号抽取；外发 LLM 前执行 `redact_pii_for_llm` 自动脱敏买家邮箱、电话与地址以满足 GDPR 合规；
  5. **置信度分级防翻车闸门**：视频（`.mp4`）、模糊图、无订单号扫描 PDF 及 `chargeback`/律师/安全召回高危词强制压低置信度（`<= 0.42`）并路由 `NEEDS_HUMAN`；
  6. **零主凭证暴露隔离审发台与 RBAC**：`list_safe_stores` 显式白名单列投影，严禁 `SELECT auth_secret`；审发留痕至 `review_audit_log`；管理级熔断/重置路由 `ops` 严格拦 `403`、`admin` 放行 `200`；
  7. **IMAP 常驻连接池与单店指数退避熔断**：实现 `ImapConnectionPool`（`NOOP` 保活复用 + 断连自动销毁重连）与单店指数退避熔断（`60s 告警 → 30m → 60m → 120m`），`UK_HOME` 熔断后仅跳过该店，US/DE 正常拉信起草；
  8. **LAOWU AGI 双重同步完成**：`mcp_mail_support.py` 已挂载至 `cordis.patch.yml`，`dsh_desktop_launcher.py` 插件页已自动展示第 3 张卡片（共 3 插件 · 29 Tool）。

---

## 三、关键目录与文件索引

```text
f:\简历项目验证\
├── .venv\                              # Python 3.12.13 隔离虚拟环境（含 deepagents/fastapi/playwright/mcp/pywebview/openpyxl/pillow）
├── .env / .env.example                 # 本地 DeepSeek API 配置（.env 已加 .gitignore，严禁打包或泄露）
├── HANDOFF.md                          # 本交接文档
├── LAOWU AGI.lnk                       # 无黑框启动 LAOWU AGI 快捷方式（桌面同步存在一份）
├── 跨境AI_Harness工作台.lnk             # 无黑框启动纯 Python Harness 桌面端快捷方式（8015 端口）
├── dsh_desktop_launcher.py             # LAOWU AGI 定制皮肤、奶龙图标、持久化会话与插件页卡片注入启动器
├── desktop_app.py                      # 纯 Python Harness 桌面工作台入口（8015 端口）
├── build_desktop_exe.py                # PyInstaller 无黑框绿色 EXE 打包脚本
├── mcp_amazon_review.py                # 项目一 FastMCP stdio 服务（8 项工具，已挂入 LAOWU AGI）
├── mcp_ops_bi.py                       # 项目二 FastMCP stdio 服务（11 项工具，已挂入 LAOWU AGI）
├── mcp_mail_support.py                 # 项目三 FastMCP stdio 服务（10 项工具，已挂入 LAOWU AGI）
├── assets\                             # 草原壁纸 laowu_agi_bg.jpg + 透明奶龙头 laowu_nailong.png/.ico
├── harness_core\                       # 零业务耦合真 Harness 底座（auth/config/db_core/sandbox/registry/agent_engine/server/static）
├── plugins\
│   ├── amazon_review\                  # 项目一插件（SKILL.md + 8 Tools + Playwright 三级降级 + 纠偏/翻译/导出）
│   ├── ops_bi\                         # 项目二插件（SKILL.md + 11 Tools + 只读数仓 + 异常雷达 + 混合检索 + 公式生表 + audit_numbers）
│   └── mail_support\                   # 项目三插件（SKILL.md + 10 Tools + 五段式RAG + 硬隔离KB + Pillow/PDF/SHA256 + IMAP常驻池熔断）
├── chrome_extension\                   # Chrome MV3 5 层正交切片插件（直连 127.0.0.1:8015）
├── dsh_runtime\                        # 官方 @deepseek-ai/dsh@0.3.0-rc.2 本地运行时
├── data\                               # amazon_reviews.db / ecommerce_dw.db / mail_support.db / company_sop.md / harness_platform.db / webview_profile\
├── exports\                            # 受控沙箱导出目录（Excel / HTML / MD）
└── tests\                              # 42 项自动化单测（13 + 7 + 9 + 13，全绿）
```

---

## 四、下一步待办清单（Next Steps，新对话可直接接力）

1. **验证 LAOWU AGI 插件页与三大 MCP 实机对话调用**：
   - 双击桌面 `LAOWU AGI.lnk`，确认：① 顶部正中央灵动岛窗口控制胶囊不遮挡任何按钮；② 点击左侧「插件」，3 个自研插件卡片（共 29 项 Tool）已整齐显示在右侧主区「内置插件配置」正上方；③ 在对话框实测调用 `amazon-review`、`ops-bi` 与 `mail-support` 工具。
2. **工作经历高频考点快验**（可选）：
   - 贵达科技：Listing 103 项硬校验 + `U²-Net` 主体像素零改动白底图；
   - 建材科技：多源政采「URL + 项目编号/标题指纹」双重去重 + JSON Schema 初筛与人工复核池。
3. **最终面试彩排与交付打包**：
   - 整理 3 分钟现场演示剧本（打开 `LAOWU AGI` / 展示 41/41 全绿单测 / 打开带原生公式 Excel / 演示 RBAC 403 拦截与单店 IMAP 熔断）；
   - 如需对外发送纯 Python 绿色 EXE，运行 `build_desktop_exe.py` 并做零密钥扫描。

---

## 五、新对话快速开工命令

```powershell
Set-Location -LiteralPath 'f:\简历项目验证'
# 1. 验证全仓自动化单测（离线确定性模式，预期 41 passed）
$env:LLM_API_KEY='your_api_key_here'; .venv\Scripts\python.exe -m pytest -v

# 2. 启动 LAOWU AGI 定制桌面端（或直接双击桌面 LAOWU AGI.lnk）
.venv\Scripts\pythonw.exe dsh_desktop_launcher.py

# 3. 启动纯 Python Harness 工作台（含 Chrome MV3 8015 回传接口）
.venv\Scripts\pythonw.exe desktop_app.py
```
