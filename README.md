# Cross-Border AI Agent Harness Platform

> 插件式跨境电商 AI Agent 平台（Harness）与三大业务插件（Amazon 评论洞察 / 经营问数与异常巡检 / 多语种邮件客服草稿）  
> 核心理念：**确定性代码负责计算、权限与校验，大模型负责理解、编排与生成。**

## 1. 整体架构

```text
User / DeepSeek Client (MCP) / Web UI (FastAPI)
                    │
        ┌───────────┴───────────┐
        ▼                       ▼
  Harness Core             FastMCP Servers (stdio)
  - LangChain Deep Agents  - mcp_amazon_review.py (8 Tools)
  - SkillsMiddleware       - mcp_ops_bi.py        (11 Tools)
  - PluginRegistry         - mcp_mail_support.py  (10 Tools)
  - RBAC (PBKDF2-SHA256)
  - Sandbox File Guard
        │
        ├──► plugins/amazon_review   (Chrome MV3 + Playwright 限速降级 + 分层加权纠偏 + 研报导出)
        ├──► plugins/ops_bi          (SQLite 双重只读数仓 + 28天中位数异常雷达 + 混合检索 SOP + 公式 Excel + audit_numbers)
        └──► plugins/mail_support    (五段式 RAG + 店铺/品类硬隔离 KB + GDPR PII 脱敏 + 多模态附件 + IMAP 单店熔断)
```

## 2. 核心能力与实测指标

| 模块 | 工具数 | 核心技术与实测结果 |
| --- | :---: | --- |
| **Harness 底座** | — | `harness_core/` 零业务耦合，启动自动扫描注册插件 Tool、REST 接口与 `SKILL.md`；PBKDF2-SHA256 加盐鉴权、`admin / operator` RBAC（越权返回 403）与防路径穿越沙箱 |
| **插件一 · Amazon 评论洞察** | 8 | Chrome MV3 五层组合筛选 + Playwright 限速退避冷却（不做验证码破解）；德/法站 8 竞品 1,825 条公开评论；官方星级分层加权纠偏（如 `B0GDFC6T4M` 3.54★ → 4.35★）；AI 内容哈希缓存；一键导出 Excel / HTML / Markdown |
| **插件二 · 经营问数与异常巡检** | 11 | SQLite 双重只读锁（`mode=ro` + `PRAGMA query_only=ON`）；Function Calling 确定性查询替代模型直写 SQL；28 天滚动中位数异常雷达 + 0.7 BM25 / 0.3 余弦本地混合检索（预留 ChromaDB / bge-m3 接口）；`openpyxl` 原生公式生表 + `audit_numbers` 数值核对 |
| **插件三 · 多语种邮件客服草稿** | 10 | 英文系统块剥离 + 7 语种识别 + 店铺/品类硬隔离知识库（支持在线按条目热更新）；外发 LLM 前自动脱敏买家邮箱/电话/地址（GDPR PII 脱敏）；`pillow-heif` HEIC 转 JPEG、Pillow 清晰度检测、SHA-256 去重、`pypdf` 抽单；低置信度/高风险强制转人工；授权码仅存服务端 + IMAP 单店指数退避熔断 |

## 3. 快速启动与自动化验收

```bash
# 1. 配置环境变量模板（请勿将真实 .env 提交到仓库）
cp .env.example .env

# 2. 运行全仓自动化测试（42 项离线确定性验收全部通过）
python -m pytest -v

# 3. 启动纯 Python Harness 桌面工作台（默认 8015 端口）
python desktop_app.py
```

## 4. 安全与合规声明

- 本仓库仅包含脱敏样例数据与公开评论演示样本，不包含任何真实买家隐私数据或线上企业凭证。
- `.env` 与本地数据库/浏览器会话目录均已配置在 `.gitignore` 中，打包脚本亦已显式排除敏感文件。
- 采集模块遵循限速退避原则：遇 429 / 登录墙 / 验证码即停止当前链路并进入冷却，不做验证码破解。
