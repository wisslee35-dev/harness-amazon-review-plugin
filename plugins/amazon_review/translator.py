"""
评论语种自动识别 + DeepSeek / OpenAI 兼容批量中文翻译 + 双层 SQLite 缓存。

设计原则：
1. 确定性语种识别：先用字符集 + 高频词规则毫秒级识别 de / fr / ja / es / it / zh / en；
2. 双层缓存：翻译结果落盘 review_translations 表，同一 review_id 永不重复扣费；
3. 接 DeepSeek API（复用 .env 的 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL）：
   - 有 Key 时按每 6 条一批调用 DeepSeek 精翻为自然中文；
   - 无 Key 时使用本地多语种电商高频词典生成可读参考译文（mode=local_glossary_fallback），
     保证面试官开箱不填 Key 也能完整演示双语对照流程。
"""

import json
import os
import re
import sys
from typing import Any

from dotenv import load_dotenv

from plugins.amazon_review.db import DEFAULT_DB_PATH, get_conn, init_db, utc_now_iso
from harness_core.config import get_harness_config

BASE_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
load_dotenv(os.path.join(BASE_DIR, ".env"))

LANG_LABELS = {
    "de": "德语 (DE)",
    "en": "英语 (EN)",
    "fr": "法语 (FR)",
    "ja": "日语 (JA)",
    "es": "西班牙语 (ES)",
    "it": "意大利语 (IT)",
    "zh": "中文 (ZH)",
}

# 离线开箱参考词典（无 Key 时提供基础电商语义参考，填入 DeepSeek Key 自动切全文精翻）
_OFFLINE_GLOSSARY = [
    (r"\bhandwärmer\b|\btaschenwärmer\b", "暖手宝"),
    (r"\bheizeffekt zu gering\b", "加热效果太弱"),
    (r"\bne chauffe pas suffisamment\b", "加热不够暖和"),
    (r"\bsans intérêt\b|\baucun intérêt\b", "毫无价值/不推荐"),
    (r"\bhaben den geist aufgegeben\b", "彻底坏了/报废了"),
    (r"\bnur einmal verwendet\b", "只用了一次"),
    (r"\bwürde ich nicht mehr kaufen\b", "不会再买了"),
    (r"\breçu de la mauvaise couleur\b", "收到了错误的颜色"),
    (r"\bcommandé en rose\b", "订购的是粉色"),
    (r"\breçu en noir\b", "收到的是黑色"),
    (r"\bonly worked for\b", "仅仅正常工作了"),
    (r"\b2 weeks\b", "2周"),
    (r"\bsuper warm\b", "非常暖和"),
    (r"\bsuper handy\b", "非常顺手/便携"),
    (r"\btop gerät\b", "很棒的设备"),
    (r"\bpreis\b", "价格"),
    (r"\bunschlagbar\b", "无敌/性价比极高"),
    (r"\bschön warm\b", "非常暖和"),
    (r"\bclear recommendation\b", "强烈推荐"),
    (r"\bthree different heat levels\b", "三档温度调节"),
    (r"\bcharged quickly\b", "充电很快"),
    (r"\bbroken zipper\b", "拉链破损"),
    (r"\bdamaged box\b", "包装箱破损"),
    (r"\bgreat lumbar support\b", "腰部支撑极佳"),
    (r"\bvery comfortable\b", "非常舒适"),
]


def detect_language(text: str) -> str:
    s = (text or "").strip()
    if not s:
        return "en"
    if re.search(r"[\u3040-\u30ff]", s):
        return "ja"
    if re.search(r"[\u4e00-\u9fff]", s):
        return "zh"
    low = s.lower()
    if re.search(r"[äöüß]", low) or any(
        w in low for w in (" sehr ", " und ", " nicht ", " wärme", " gerät", " preis", " gekauft", " rezension")
    ):
        return "de"
    if re.search(r"[éèêëàâçùûôîœ]", low) and any(
        w in low for w in (" pour ", " avec ", " pas ", " très ", " reçu ", " couleur", " chauffe", " intérêt")
    ):
        return "fr"
    if re.search(r"[ñ¿¡áéíóú]", low) and any(w in low for w in (" muy ", " pero ", " para ", " producto")):
        return "es"
    if any(w in low for w in (" molto ", " prodotto ", " qualità ", " spedizione ")):
        return "it"
    return "en"


def _offline_translate_text(text: str, lang: str) -> str:
    if not text.strip():
        return ""
    if lang == "zh":
        return text
    out = text
    hits = 0
    for pattern, zh in _OFFLINE_GLOSSARY:
        new_out, n = re.subn(pattern, zh, out, flags=re.I)
        if n > 0:
            hits += n
            out = new_out
    lang_name = LANG_LABELS.get(lang, lang.upper())
    if hits > 0:
        return f"[离线参考译文·{lang_name}] {out}"
    return f"[已识别为 {lang_name} · 配置 DeepSeek API Key 即可一键全文精翻] {text}"


def _llm_translate_batch(batch: list[dict[str, Any]], harness_cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    cfg = harness_cfg or {}
    api_key = os.getenv("LLM_API_KEY", "").strip()
    base_url = os.getenv("LLM_BASE_URL", "https://api.deepseek.com").strip()
    model = (cfg.get("model") or os.getenv("LLM_MODEL", "deepseek-chat")).strip()

    if model == "local-rule" or not api_key or api_key == "your_api_key_here":
        results = []
        for r in batch:
            lang = detect_language(f"{r['title']} {r['body']}")
            results.append(
                {
                    "review_id": r["review_id"],
                    "detected_lang": lang,
                    "title_zh": _offline_translate_text(r["title"], lang) if r["title"] else "",
                    "body_zh": _offline_translate_text(r["body"], lang),
                    "translator_mode": "local_glossary_fallback",
                }
            )
        return results

    from openai import OpenAI

    client = OpenAI(api_key=api_key, base_url=base_url)
    payload = [
        {"review_id": r["review_id"], "title": r["title"][:200], "body": r["body"][:1000]}
        for r in batch
    ]
    prompt = (
        "你是跨境电商多语种评论翻译专家。请识别以下每条亚马逊评论的源语言代码（de/en/fr/ja/es/it/zh），"
        "并将 title 和 body 翻译成自然流畅的简体中文。严格只返回 JSON 数组（不要任何多余说明或代码块标记），"
        "每项包含字段：review_id, detected_lang, title_zh, body_zh。\n"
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
            it = by_id[rid]
            out.append(
                {
                    "review_id": rid,
                    "detected_lang": str(it.get("detected_lang") or detect_language(r["body"])).lower(),
                    "title_zh": str(it.get("title_zh", "")),
                    "body_zh": str(it.get("body_zh", "")),
                    "translator_mode": f"llm:{model}",
                }
            )
        else:
            lang = detect_language(f"{r['title']} {r['body']}")
            out.append(
                {
                    "review_id": rid,
                    "detected_lang": lang,
                    "title_zh": _offline_translate_text(r["title"], lang) if r["title"] else "",
                    "body_zh": _offline_translate_text(r["body"], lang),
                    "translator_mode": "local_glossary_fallback",
                }
            )
    return out


def run_incremental_translation(
    asin: str,
    review_ids: list[str] | None = None,
    batch_size: int = 6,
    force_retranslate: bool = False,
    db_path: str = DEFAULT_DB_PATH,
) -> dict[str, Any]:
    """
    增量批量识别语种并翻译成中文（双层缓存，已翻译评论 0 费用跳过）。
    支持指定单条/多条 review_ids，或不传时翻译整个 ASIN 的全部未翻译评论。
    """
    init_db(db_path)
    harness_cfg = get_harness_config()
    asin_clean = asin.strip().upper()
    conn = get_conn(db_path)
    try:
        if force_retranslate:
            if review_ids:
                placeholders = ",".join("?" for _ in review_ids)
                conn.execute(
                    f"DELETE FROM review_translations WHERE asin = ? AND review_id IN ({placeholders})",
                    [asin_clean, *review_ids],
                )
            else:
                conn.execute("DELETE FROM review_translations WHERE asin = ?", (asin_clean,))

        if review_ids:
            placeholders = ",".join("?" for _ in review_ids)
            total_target = conn.execute(
                f"SELECT COUNT(*) FROM raw_reviews WHERE asin = ? AND review_id IN ({placeholders})",
                [asin_clean, *review_ids],
            ).fetchone()[0]
            pending = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT r.review_id, r.title, r.body
                    FROM raw_reviews r
                    LEFT JOIN review_translations t ON r.review_id = t.review_id
                    WHERE r.asin = ? AND r.review_id IN ({placeholders}) AND t.review_id IS NULL
                    ORDER BY r.review_id
                    """,
                    [asin_clean, *review_ids],
                ).fetchall()
            ]
        else:
            total_target = conn.execute(
                "SELECT COUNT(*) FROM raw_reviews WHERE asin = ?", (asin_clean,)
            ).fetchone()[0]
            pending = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT r.review_id, r.title, r.body
                    FROM raw_reviews r
                    LEFT JOIN review_translations t ON r.review_id = t.review_id
                    WHERE r.asin = ? AND t.review_id IS NULL
                    ORDER BY r.review_id
                    """,
                    (asin_clean,),
                ).fetchall()
            ]

        cache_hits = total_target - len(pending)
        batches_called = 0
        newly_translated = 0
        used_mode = "cache_only"
        now = utc_now_iso()

        effective_batch = batch_size or harness_cfg["batch_size"]
        for i in range(0, len(pending), effective_batch):
            chunk = pending[i : i + effective_batch]
            translated_list = _llm_translate_batch(chunk, harness_cfg=harness_cfg)
            batches_called += 1
            for item in translated_list:
                used_mode = item.get("translator_mode", "local_glossary_fallback")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO review_translations (
                        review_id, asin, detected_lang, title_zh, body_zh, translator_mode, translated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["review_id"],
                        asin_clean,
                        item["detected_lang"],
                        item["title_zh"],
                        item["body_zh"],
                        used_mode,
                        now,
                    ),
                )
                newly_translated += 1

        conn.commit()
        return {
            "asin": asin_clean,
            "total_target": total_target,
            "cache_hits": cache_hits,
            "newly_translated": newly_translated,
            "batches_called": batches_called,
            "translator_mode": used_mode,
            "estimated_cost_rmb": round(batches_called * 0.02, 2) if used_mode.startswith("llm:") else 0.0,
        }
    finally:
        conn.close()
