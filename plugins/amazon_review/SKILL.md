---
name: amazon_review
title: Amazon 评论双引擎洞察与纠偏研报技能
version: 3.0.0
category: 跨境选品与舆情洞察
description: 用于查询 Amazon 已采集竞品、执行统计学分层加权纠偏、检索 1-2 星高赞差评原文/译文、查看防风控降级与多账号限流状态，以及一键导出 Excel/HTML/Markdown 研报。
---

# Amazon 评论双引擎洞察技能操作规程（SOP）

## 1. 适用场景
当用户提出以下任一需求时，必须激活本技能并按规程编排调用确定性工具：
- **深度采集新竞品（尽量多抓/全部评论）**：用户给出 Amazon 商品链接或 ASIN 要求采集全部评论/深度采集时，**必须优先调用** `dispatch_chrome_deep_crawl(url_or_asin=..., keywords=...)`，并根据商品品类与站点语言在 `keywords` 中自动传入 8~15 个高频品类关键词；下发后**严禁再调用通用 playwright MCP（browser_navigate）打开无 Cookie 空白浏览器**，只需调用 `check_crawl_task_status(task_id)` 跟进本机 Chrome 扩展的实时进度；
- **快速预览抓取（无 Chrome 登录态）**：仅当用户明确要求快速看十几条公开页样本时，调用 `crawl_amazon_product_reviews(url_or_asin=...)` 走 Playwright 三级降级预览；
- 查询本地已采集的 Amazon 竞品 ASIN 列表与评论覆盖情况；
- 分析某个 ASIN 的星级纠偏结果、核心卖点/痛点分布、使用人群/场景与变体差评率；
- 检索 1-2 星差评原文与中文译文作为产品改进证据；
- 一键导出 Excel（4-Sheet 交叉表）、离线 HTML 与 Markdown 研报；
- 查看多账号防限流轮换池状态或 Playwright 三级防风控降级策略状态。

## 2. 工程铁律（防幻觉护栏）
1. **算术归代码，解读归 AI**：严禁自行估算均星、差评率、纠偏权重或评论数量，所有数字必须 100% 源自 `get_stratified_review_insights` 等确定性工具的返回 JSON。
2. **证据闭环**：输出产品改进建议或差评痛点归因时，必须先调用 `search_amazon_reviews(asin=..., only_negative=True)` 拉取真实差评原文/译文作为佐证。
3. **纠偏解释**：汇报评分时必须同时给出「样本原始均星」与「分层加权纠偏均星」，并说明纠偏消除的是“高星截断、差评抓全”导致的抽样偏差。

## 3. 标准工具编排顺序
1. 若用户未指定 ASIN，先调用 `list_amazon_products` 获取已入库 ASIN 列表；
2. 需要洞察分析时，调用 `get_stratified_review_insights(asin)` 获取确定性纠偏指标；
3. 需要差评根因与证据时，追加调用 `search_amazon_reviews(asin, only_negative=True, limit=5)`；
4. 需要交付物时，调用 `export_amazon_report(asin)` 生成 Excel + HTML + Markdown 研报至 `exports/` 沙箱；
5. 需要风控排查时，调用 `check_rate_limit_pool` 或 `inspect_fallback_scheduler_plan`。
