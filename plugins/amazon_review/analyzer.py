"""
双层缓存批量 AI 洞察抽取 + 统计学分层加权纠偏 + 变体/VP 交叉分析引擎。

核心亮点：
1. 通用可配置品类 Schema（general 通用跨境电商 / home_furniture 家居床垫 / electronics 3C数码），不再写死单一品类；
2. 双层本地缓存：仅对尚未进入 ai_extractions 的评论按每 6 条一批调用 LLM（未配 Key 时自动走确定性规则兜底）；
3. 统计学分层加权纠偏：
   weight[star] = true_site_pct[star] / sample_pct[star]
   若站内真实星级占比尚未提供，则自动降级为等权并显式提示，绝不伪造数据；
4. 变体（Variant）与 VP（Verified Purchase）交叉统计，精准定位单个 SKU 变体的差评痛点。
"""

import json
import os
import sys
from collections import defaultdict
from typing import Any

from dotenv import load_dotenv

from plugins.amazon_review.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso
from harness_core.config import get_harness_config

BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(BASE_DIR, ".env"))

CATEGORY_SCHEMAS: dict[str, dict[str, Any]] = {
    "general": {
        "label": "通用跨境电商",
        "buyer_roles": ["Self", "Family", "Gift", "Business"],
        "user_roles": ["Self", "Family", "Kids", "Elderly", "Pet", "Office/Team", "Guest"],
        "focus_hint": "如：性价比高、做工质感好、尺寸偏差、材质异味、包装破损、物流慢、耐用度不足、客服响应慢、安装方便等",
    },
    "apparel": {
        "label": "服装 / 鞋靴 / 箱包配饰",
        "buyer_roles": ["Self", "Family", "Gift"],
        "user_roles": ["Self", "Men", "Women", "Kids", "Elderly", "Couple"],
        "focus_hint": "如：尺码偏小、尺码偏大、版型合身显瘦、面料舒适透气、起球/掉毛、洗后缩水/掉色、实物色差、拉链/走线做工差、发错尺码/颜色等",
    },
    "electronics": {
        "label": "3C 数码 / 小家电",
        "buyer_roles": ["Self", "Family", "Gift", "Business"],
        "user_roles": ["Self", "Gamer", "Student", "Commuter", "Office/Team", "Kids", "Elderly"],
        "focus_hint": "如：发热快/温度足、续航持久、充电发热/充不进电、用几天就坏/耐用差、小巧便携、连接断流、噪音大、发错颜色/配件缺失、售后慢等",
    },
    "home_furniture": {
        "label": "家居 / 床垫 / 家具",
        "buyer_roles": ["Self", "Family", "Gift"],
        "user_roles": ["Self", "Parents", "Couple", "Kids", "Guest"],
        "focus_hint": "如：腰部支撑好、软硬适中、静音抗干扰、回弹不足/偏矮、偏热透气一般、边缘支撑略软、安装困难/缺螺丝、拉链/包装破损、新材气味等",
    },
    "kitchen": {
        "label": "厨房用品 / 餐饮器具",
        "buyer_roles": ["Self", "Family", "Gift"],
        "user_roles": ["Self", "Family", "Chef/HomeCook", "Kids", "Guest"],
        "focus_hint": "如：易清洗/不粘锅、导热快、密封漏水/漏气、材质生锈/掉漆、容量偏小、手柄发烫、玻璃/陶瓷易碎、性价比高等",
    },
    "beauty_personal_care": {
        "label": "美妆 / 个护 / 个人健康",
        "buyer_roles": ["Self", "Family", "Gift"],
        "user_roles": ["Self", "Women", "Men", "SensitiveSkin", "Elderly", "Teens"],
        "focus_hint": "如：吸收快不油腻、保湿/控油效果好、过敏/刺激皮肤、香味刺鼻、漏液/泵头损坏、持妆/留香短、疑似假货/临期、性价比高等",
    },
    "sports_outdoors": {
        "label": "运动 / 户外 / 露营装备",
        "buyer_roles": ["Self", "Family", "Gift"],
        "user_roles": ["Self", "Hiker/Camper", "Runner", "Cyclist", "Kids", "Team"],
        "focus_hint": "如：轻便易收纳、防水防风好、保暖性强、不防滑/承重不足、拉链/卡扣易断、搭建困难、户外续航不足、耐磨耐用等",
    },
    "toys_baby": {
        "label": "母婴 / 玩具 / 儿童用品",
        "buyer_roles": ["Parents", "Family", "Gift"],
        "user_roles": ["Baby", "Toddler", "Kids", "Parents"],
        "focus_hint": "如：孩子很喜欢、材质安全无异味、边角毛刺/小零件安全隐患、易损坏/不耐摔、拼装困难、益智启蒙好、电池消耗快、送礼体面等",
    },
    "pet_supplies": {
        "label": "宠物用品 / 宠物食品",
        "buyer_roles": ["PetOwner", "Family", "Gift"],
        "user_roles": ["Dog", "Cat", "SmallPet", "MultiPet"],
        "focus_hint": "如：宠物很爱用/适口性好、耐咬耐磨、易被咬坏、尺寸偏小不合体、有异味/宠物拒食、易清理/可机洗、漏水/防滑差等",
    },
    "tools_garden": {
        "label": "五金工具 / 庭院园艺 / 照明",
        "buyer_roles": ["Self", "Family", "Business"],
        "user_roles": ["DIYer", "Homeowner", "Gardener", "Professional"],
        "focus_hint": "如：亮度足/氛围好、太阳能续航短、防水IP等级虚标、动力强劲、电池不通用、材质偏薄易变形、安装简便、线材太短等",
    },
    "automotive": {
        "label": "汽配 / 车载用品",
        "buyer_roles": ["Self", "Family", "Business"],
        "user_roles": ["Driver", "Commuter", "Family", "Mechanic"],
        "focus_hint": "如：车型精准匹配、尺寸不兼容/装不上、固定不牢易松动、材质耐高温、吸力/亮度足、异响/异味、安装说明不清等",
    },
    "office_stationery": {
        "label": "办公文具 / 效率配件",
        "buyer_roles": ["Self", "Business", "Gift"],
        "user_roles": ["Office/Team", "Student", "RemoteWorker", "Self"],
        "focus_hint": "如：书写顺滑/纸质厚实、漏墨/断墨、人体工学舒适、承重/稳固性差、收纳容量大、性价比高、包装压损等",
    },
}


def _rule_extract_one(stars: int, title: str, body: str, schema_name: str = "general") -> dict[str, str]:
    """未配置 LLM_API_KEY 时的确定性规则兜底，保证零成本开箱可体验。"""
    text = f"{title} {body}".lower()

    # 1. 购买者与使用者识别
    if any(k in text for k in ("gift", "birthday", "christmas", "present")):
        buyer = "Gift"
    elif any(k in text for k in ("office", "company", "team", "workplace", "client")):
        buyer = "Business"
    elif any(k in text for k in ("parents", "mom", "dad", "son", "daughter", "kid", "child", "husband", "wife")):
        buyer = "Family"
    else:
        buyer = "Self"

    if any(k in text for k in ("parents", "mom", "dad", "elderly")):
        user = "Parents" if schema_name == "home_furniture" else "Elderly"
    elif any(k in text for k in ("son", "daughter", "kid", "child", "teenage")):
        user = "Kids"
    elif any(k in text for k in ("partner", "husband", "wife", "we both", "couple")):
        user = "Couple" if schema_name == "home_furniture" else "Family"
    elif any(k in text for k in ("guest", "spare room")):
        user = "Guest"
    elif any(k in text for k in ("dog", "cat", "pet")):
        user = "Pet"
    elif any(k in text for k in ("office", "work", "team")):
        user = "Office/Team"
    else:
        user = "Self"

    evidence = (
        "明确陈述"
        if any(k in text for k in ("bought for", "purchased for", "ordered for", "for myself", "for my", "gift for", "guest room"))
        else "上下文推断"
    )

    # 2. 使用场景
    if user in ("Parents", "Elderly"):
        scene = "给长辈/父母使用"
    elif user == "Kids":
        scene = "儿童/青少年使用"
    elif user == "Guest":
        scene = "客房/备用场景"
    elif user == "Office/Team":
        scene = "办公/商用场景"
    elif buyer == "Gift":
        scene = "送礼场景"
    elif user == "Couple":
        scene = "伴侣/家庭共用"
    else:
        scene = "个人日常自用"

    # 3. 核心卖点/痛点抽取
    if any(k in text for k in ("broken", "damaged", "torn", "zipper", "crack", "defect", "dead on arrival")):
        focus = "做工缺陷/包装破损"
    elif any(k in text for k in ("battery", "charge", "overheat", "hot", "sweat")):
        focus = "发热/续航/透气问题"
    elif any(k in text for k in ("smell", "odor", "off-gassing")):
        focus = "材质异味"
    elif any(k in text for k in ("size", "small", "short", "20cm", "24cm", "inflate", "expand", "fit")):
        focus = "尺寸/回弹不符预期" if schema_name == "home_furniture" else ("小巧便携/尺寸合适" if stars >= 4 else "尺寸/规格不符预期")
    elif any(k in text for k in ("return", "refund", "customer service", "support", "warranty")):
        focus = "售后/退换体验"
    elif any(k in text for k in ("connect", "bluetooth", "wifi", "app", "disconnect")):
        focus = "连接/软件稳定性"
    elif any(k in text for k in ("heavy", "shipping", "delivery", "late", "box")):
        focus = "物流/搬运体验"
    elif any(k in text for k in ("support", "back pain", "lumbar", "comfortable", "comfort")):
        focus = "舒适度/支撑性好"
    elif any(k in text for k in ("quiet", "motion", "noise", "silent")):
        focus = "静音/抗干扰表现好"
    elif any(k in text for k in ("value", "price", "worth", "affordable", "cheap")):
        focus = "性价比高"
    elif any(k in text for k in ("quality", "sturdy", "durable", "solid", "love", "great")):
        focus = "整体品质满意"
    else:
        focus = "综合体验一般" if stars == 3 else ("核心功能满意" if stars >= 4 else "功能未达预期")

    sentiment = "positive" if stars >= 4 else ("neutral" if stars == 3 else "negative")
    return {
        "buyer_role": buyer,
        "user_role": user,
        "evidence_type": evidence,
        "usage_scene": scene,
        "key_focus": focus,
        "sentiment": sentiment,
    }


def _llm_extract_batch(
    batch: list[dict[str, Any]],
    schema_name: str = "general",
    product_title: str = "",
    harness_cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """按批调用 Harness 配置的模型进行结构化抽取（无 Key 或选 local-rule 时自动走离线确定性规则）。"""
    cfg = harness_cfg or {}
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
    model = (cfg.get("model") or os.getenv("LLM_MODEL", "deepseek-chat")).strip()
    reasoning_hint = cfg.get("reasoning_hint", "")

    if model == "local-rule" or not api_key or api_key == "your_api_key_here":
        return [
            {
                **_rule_extract_one(r["stars"], r["title"], r["body"], schema_name),
                "review_id": r["review_id"],
                "extractor_mode": "local_rule_fallback",
            }
            for r in batch
        ]

    from openai import OpenAI

    schema_cfg = CATEGORY_SCHEMAS.get(schema_name, CATEGORY_SCHEMAS["general"])
    client = OpenAI(api_key=api_key, base_url=base_url)
    payload = [
        {"review_id": r["review_id"], "stars": r["stars"], "title": r["title"], "body": r["body"][:800]}
        for r in batch
    ]
    prod_ctx = f"当前分析的具体商品为：「{product_title[:120]}」。\n" if product_title else ""
    effort_ctx = f"推理要求：{reasoning_hint}\n" if reasoning_hint else ""
    prompt = (
        f"你是跨境电商消费者洞察分析师，当前分析品类为「{schema_cfg['label']}」。\n"
        f"{prod_ctx}{effort_ctx}"
        "请严格结合该商品的真实功能特点（例如暖手宝夸“热/便携”是正面卖点，不要套用其他品类的无关词汇）对以下评论做批量结构化抽取，"
        "严格只返回 JSON 数组（不要任何解释或 Markdown 标记），每个元素必须包含：\n"
        f"- review_id: 原样返回\n"
        f"- buyer_role: 仅限 {schema_cfg['buyer_roles']}\n"
        f"- user_role: 仅限 {schema_cfg['user_roles']}\n"
        "- evidence_type: 仅限 ['明确陈述', '上下文推断']\n"
        "- usage_scene: 贴合该商品的简短中文使用场景（4~10字）\n"
        f"- key_focus: 贴合该商品的简短中文核心痛点或卖点，同类表达尽量归并统一（4~10字，参考方向：{schema_cfg['focus_hint']}）\n"
        "- sentiment: 仅限 ['positive', 'neutral', 'negative']\n"
        f"评论列表：{json.dumps(payload, ensure_ascii=False)}"
    )
    resp = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        temperature=0.0,
    )
    raw = (resp.choices[0].message.content or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`").replace("json", "", 1).strip()
    parsed = json.loads(raw)
    by_id = {str(item.get("review_id")): item for item in parsed if isinstance(item, dict)}

    out: list[dict[str, Any]] = []
    for r in batch:
        rid = r["review_id"]
        if rid in by_id:
            item = by_id[rid]
            out.append(
                {
                    "review_id": rid,
                    "buyer_role": str(item.get("buyer_role", "Self")),
                    "user_role": str(item.get("user_role", "Self")),
                    "evidence_type": str(item.get("evidence_type", "上下文推断")),
                    "usage_scene": str(item.get("usage_scene", "日常自用")),
                    "key_focus": str(item.get("key_focus", "综合体验")),
                    "sentiment": str(item.get("sentiment", "neutral")),
                    "extractor_mode": f"llm:{model}",
                }
            )
        else:
            out.append(
                {
                    **_rule_extract_one(r["stars"], r["title"], r["body"], schema_name),
                    "review_id": rid,
                    "extractor_mode": "local_rule_fallback",
                }
            )
    return out


def run_incremental_extraction(
    asin: str,
    schema_name: str = "general",
    batch_size: int = 6,
    force_reextract: bool = False,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """
    增量批量抽取（双层缓存）：
    - 默认仅查询 raw_reviews 中尚未进入 ai_extractions 的评论；
    - 每 6 条拼成一批调用一次，重跑 0 费用。
    """
    init_db(db_path)
    harness_cfg = get_harness_config()
    asin_clean = asin.strip().upper()
    conn = get_conn(db_path)
    try:
        if force_reextract:
            conn.execute("DELETE FROM ai_extractions WHERE asin = ?", (asin_clean,))

        conn.execute(
            "UPDATE products SET category_schema = ?, updated_at = ? WHERE asin = ?",
            (schema_name, utc_now_iso(), asin_clean),
        )

        prod_row = conn.execute("SELECT title FROM products WHERE asin = ?", (asin_clean,)).fetchone()
        product_title = prod_row["title"] if prod_row else ""

        total_raw = conn.execute(
            "SELECT COUNT(*) FROM raw_reviews WHERE asin = ?", (asin_clean,)
        ).fetchone()[0]

        pending = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.review_id, r.stars, r.title, r.body
                FROM raw_reviews r
                LEFT JOIN ai_extractions e ON r.review_id = e.review_id
                WHERE r.asin = ? AND e.review_id IS NULL
                ORDER BY r.review_id
                """,
                (asin_clean,),
            ).fetchall()
        ]

        cache_hits = total_raw - len(pending)
        batches_called = 0
        newly_extracted = 0
        now = utc_now_iso()
        used_mode = "cache_only"

        effective_batch = batch_size or harness_cfg["batch_size"]
        for i in range(0, len(pending), effective_batch):
            chunk = pending[i : i + effective_batch]
            extracted_list = _llm_extract_batch(chunk, schema_name=schema_name, product_title=product_title, harness_cfg=harness_cfg)
            batches_called += 1
            for item in extracted_list:
                used_mode = item.get("extractor_mode", "local_rule_fallback")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ai_extractions (
                        review_id, asin, schema_name, buyer_role, user_role,
                        evidence_type, usage_scene, key_focus, sentiment,
                        extractor_mode, extracted_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["review_id"],
                        asin_clean,
                        schema_name,
                        item["buyer_role"],
                        item["user_role"],
                        item["evidence_type"],
                        item["usage_scene"],
                        item["key_focus"],
                        item["sentiment"],
                        used_mode,
                        now,
                    ),
                )
                newly_extracted += 1

        conn.commit()
        return {
            "asin": asin_clean,
            "schema_name": schema_name,
            "total_reviews": total_raw,
            "cache_hits": cache_hits,
            "newly_extracted": newly_extracted,
            "batches_called": batches_called,
            "extractor_mode": used_mode,
            "estimated_cost_rmb": round(batches_called * 0.03, 2) if used_mode.startswith("llm:") else 0.0,
        }
    finally:
        conn.close()


def compute_stratified_insights(
    asin: str,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """
    确定性统计学分层加权纠偏 + 变体/VP 交叉分析：
    - weight[star] = true_site_pct[star] / sample_pct[star]
    - 若站内真实星级占比缺失，则 weight=1.0 并标记 weighting_applied=False。
    """
    init_db(db_path)
    harness_cfg = get_harness_config()
    asin_clean = asin.strip().upper()
    conn = get_conn(db_path)
    try:
        prod = conn.execute(
            "SELECT asin, site, title, total_ratings, star_distribution_json, category_schema FROM products WHERE asin = ?",
            (asin_clean,),
        ).fetchone()
        if not prod:
            return {"asin": asin_clean, "exists": False, "total_analyzed": 0}

        true_dist_raw = json.loads(prod["star_distribution_json"] or "{}")
        true_dist: dict[int, float] = {int(k): float(v) for k, v in true_dist_raw.items() if str(k).isdigit()}
        weighting_applied = bool(true_dist) and abs(sum(true_dist.values()) - 1.0) < 0.05

        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT r.review_id, r.stars, r.title, r.review_date, r.helpful_votes,
                       r.variant, r.verified_purchase, r.body,
                       e.buyer_role, e.user_role, e.evidence_type, e.usage_scene, e.key_focus, e.sentiment
                FROM raw_reviews r
                JOIN ai_extractions e ON r.review_id = e.review_id
                WHERE r.asin = ?
                """,
                (asin_clean,),
            ).fetchall()
        ]
        raw_total = conn.execute("SELECT COUNT(*) FROM raw_reviews WHERE asin = ?", (asin_clean,)).fetchone()[0]
        n = len(rows)

        if n == 0:
            return {
                "asin": asin_clean,
                "exists": True,
                "site": prod["site"],
                "title": prod["title"],
                "total_ratings": prod["total_ratings"],
                "category_schema": prod["category_schema"],
                "raw_cached": raw_total,
                "total_analyzed": 0,
                "weighting_applied": weighting_applied,
                "star_weights": [],
                "by_user_role": [],
                "by_usage_scene": [],
                "by_key_focus": [],
                "by_evidence": [],
                "by_variant": [],
                "vp_summary": {},
            }

        star_counts = defaultdict(int)
        for r in rows:
            star_counts[r["stars"]] += 1

        star_weights: dict[int, float] = {}
        weight_table = []
        for s in (5, 4, 3, 2, 1):
            cnt = star_counts[s]
            sample_pct = cnt / n
            true_pct = true_dist.get(s, sample_pct) if weighting_applied else sample_pct
            w = (true_pct / sample_pct) if sample_pct > 0 else 0.0
            star_weights[s] = w
            weight_table.append(
                {
                    "stars": s,
                    "sample_count": cnt,
                    "sample_pct": round(sample_pct * 100, 2),
                    "true_site_pct": round(true_pct * 100, 2),
                    "weight": round(w, 4),
                }
            )

        def aggregate_dim(field: str) -> list[dict[str, Any]]:
            raw_cnt = defaultdict(int)
            weighted_sum = defaultdict(float)
            total_w = 0.0
            for r in rows:
                val = r[field]
                w = star_weights[r["stars"]]
                raw_cnt[val] += 1
                weighted_sum[val] += w
                total_w += w

            out = []
            for k in raw_cnt:
                raw_pct = round((raw_cnt[k] / n) * 100, 2)
                corr_pct = round((weighted_sum[k] / total_w) * 100, 2) if total_w > 0 else 0.0
                out.append(
                    {
                        "label": k,
                        "raw_count": raw_cnt[k],
                        "raw_pct": raw_pct,
                        "corrected_pct": corr_pct,
                        "bias_delta_pct": round(corr_pct - raw_pct, 2),
                    }
                )
            out.sort(key=lambda x: x["corrected_pct"], reverse=True)
            return out

        # 变体（Variant）交叉分析：各变体样本数、平均星级、1-2 星差评率、Top 痛点
        variant_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            variant_groups[r["variant"] or "Default"].append(r)

        by_variant = []
        for v_name, items in variant_groups.items():
            v_n = len(items)
            avg_stars = round(sum(x["stars"] for x in items) / v_n, 2)
            neg_items = [x for x in items if x["stars"] <= 2]
            neg_rate = round((len(neg_items) / v_n) * 100, 1)
            focus_cnt = defaultdict(int)
            for x in (neg_items or items):
                focus_cnt[x["key_focus"]] += 1
            top_focus = max(focus_cnt.items(), key=lambda kv: kv[1])[0] if focus_cnt else "-"
            by_variant.append(
                {
                    "variant": v_name,
                    "sample_count": v_n,
                    "avg_stars": avg_stars,
                    "negative_rate_pct": neg_rate,
                    "top_issue_or_focus": top_focus,
                }
            )
        by_variant.sort(key=lambda x: x["sample_count"], reverse=True)

        # VP（Verified Purchase）统计
        vp_rows = [r for r in rows if r["verified_purchase"] == 1]
        non_vp_rows = [r for r in rows if r["verified_purchase"] == 0]
        vp_summary = {
            "vp_count": len(vp_rows),
            "vp_pct": round((len(vp_rows) / n) * 100, 1),
            "vp_avg_stars": round(sum(r["stars"] for r in vp_rows) / len(vp_rows), 2) if vp_rows else 0.0,
            "non_vp_count": len(non_vp_rows),
            "non_vp_avg_stars": round(sum(r["stars"] for r in non_vp_rows) / len(non_vp_rows), 2) if non_vp_rows else 0.0,
        }

        # 均星对比（原始样本均星 vs 分层纠偏均星）
        avg_stars_raw = round(sum(r["stars"] for r in rows) / n, 2)
        total_w_all = sum(star_weights[r["stars"]] for r in rows)
        avg_stars_corrected = (
            round(sum(r["stars"] * star_weights[r["stars"]] for r in rows) / total_w_all, 2)
            if total_w_all > 0
            else avg_stars_raw
        )

        # 1-2 星差评专项痛点拆解 + 高赞差评榜 Top 10
        neg_rows = [r for r in rows if r["stars"] <= 2]
        neg_focus_cnt = defaultdict(int)
        for r in neg_rows:
            neg_focus_cnt[r["key_focus"]] += 1
        negative_focus_breakdown = [
            {
                "label": k,
                "count": v,
                "pct_of_negative": round((v / len(neg_rows)) * 100, 1) if neg_rows else 0.0,
            }
            for k, v in sorted(neg_focus_cnt.items(), key=lambda kv: kv[1], reverse=True)
        ]

        top_negative_reviews = [
            {
                "review_id": r["review_id"],
                "stars": r["stars"],
                "variant": r["variant"],
                "helpful_votes": r["helpful_votes"],
                "review_date": r["review_date"],
                "title": r["title"],
                "body": r["body"],
                "key_focus": r["key_focus"],
            }
            for r in sorted(neg_rows, key=lambda x: (-x["helpful_votes"], x["stars"], x["review_id"]))[:10]
        ]

        return {
            "asin": asin_clean,
            "exists": True,
            "site": prod["site"],
            "title": prod["title"],
            "total_ratings": prod["total_ratings"],
            "category_schema": prod["category_schema"],
            "raw_cached": raw_total,
            "total_analyzed": n,
            "weighting_applied": weighting_applied,
            "avg_stars_raw": avg_stars_raw,
            "avg_stars_corrected": avg_stars_corrected,
            "negative_count": len(neg_rows),
            "star_weights": weight_table,
            "by_sentiment": aggregate_dim("sentiment"),
            "by_user_role": aggregate_dim("user_role"),
            "by_buyer_role": aggregate_dim("buyer_role"),
            "by_usage_scene": aggregate_dim("usage_scene"),
            "by_key_focus": aggregate_dim("key_focus"),
            "by_evidence": aggregate_dim("evidence_type"),
            "by_variant": by_variant,
            "negative_focus_breakdown": negative_focus_breakdown,
            "top_negative_reviews": top_negative_reviews,
            "vp_summary": vp_summary,
        }
    finally:
        conn.close()
