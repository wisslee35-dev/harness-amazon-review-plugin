"""
多语种清洗防误判 + 店铺/品类硬隔离向量知识库（支持 ChromaDB + bge-m3 插件化架构）。

核心工程亮点：
1. 语种识别前剥离英文系统注入块：
   精准剥离 Shopify/Amazon/Zendesk 英文 Metadata、SLA 尾部提示、HTML 标签与邮件转发头，
   避免德/法/西/意语短邮件被大段英文系统模板带偏而错发英文回复。
2. 店铺 + 品类硬隔离 RAG：
   在检索预过滤阶段强制绑定 `store_id` 与 `category`（SQLite 强约束 + ChromaDB `$and` 元数据过滤），
   杜绝美国/德国床垫 120 晚试睡政策串台至英国移动空调 24 个月质保回复。
3. 可插拔向量编码与混合检索：
   - 若环境安装了 `chromadb` 且启用了 Chroma 后端，直接走 ChromaDB Collection（支持注入本地 ONNX / SentenceTransformer `BAAI/bge-m3` 编码器）；
   - 默认离线零依赖模式走 `0.7 BM25 词法 + 0.3 余弦向量`（可热插拔 `dense_encoder` 模拟/接入 `bge-m3`），零嵌入 API 费；
   - 支持 `upsert_kb_article` 在线热更新，SQLite 与向量索引原子同步生效。
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections import Counter
from typing import Any, Callable

from plugins.mail_support.db import DEFAULT_MAIL_DB_PATH, ensure_mail_db, utc_now_str

_LANG_SIGNATURES: dict[str, dict[str, Any]] = {
    "de": {
        "chars": set("äöüß"),
        "words": {
            "ich", "habe", "nicht", "bitte", "danke", "vielen", "wann", "meine",
            "bestellung", "matratze", "paket", "hallo", "noch", "ist", "mit",
            "geliefert", "wird", "sehr", "geehrte", "gruessen", "grüßen", "reklamation",
        },
    },
    "fr": {
        "chars": set("éèêàçùîôœ"),
        "words": {
            "bonjour", "merci", "commande", "livraison", "matelas", "mon", "pas",
            "est", "avec", "pour", "colis", "garantie", "veuillez", "madame", "monsieur",
        },
    },
    "es": {
        "chars": set("ñáéíóú¿¡"),
        "words": {
            "hola", "gracias", "pedido", "colchón", "colchon", "entrega", "cuando",
            "por", "favor", "mi", "está", "paquete", "garantía", "reembolso",
        },
    },
    "it": {
        "chars": set("àèéìòù"),
        "words": {
            "ciao", "grazie", "ordine", "materasso", "consegna", "quando", "mio",
            "non", "per", "favore", "pacco", "garanzia", "buongiorno",
        },
    },
}


def strip_system_blocks(raw_body: str) -> tuple[str, int]:
    """
    剥离工单/电商平台系统自动注入的英文头尾块与 HTML 噪声，仅保留买家真实正文。
    返回 (cleaned_body, stripped_char_count)。
    """
    original = raw_body or ""
    cleaned = original

    # 1. 剥离 HTML 标签（若有）
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    # 2. 剥离 --- System Metadata ... --- 整块
    cleaned = re.sub(
        r"---\s*System Metadata[^\n]*\n[\s\S]*?\n---+\s*",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    # 3. 剥离 Amazon Buyer-Seller Messaging 英文模板头尾
    cleaned = re.sub(
        r"(?is)---\s*Begin\s+Amazon\s+System\s+Notice\s*---[\s\S]*?---\s*End\s+Amazon\s+System\s+Notice\s*---",
        " ",
        cleaned,
    )
    # 4. 剥离 --- End of Customer Message --- 之后的 SLA 系统提示
    cleaned = re.sub(
        r"---\s*End of Customer Message\s*---[\s\S]*$",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    # 5. 剥离常见英文平台元数据行与转发引文头
    cleaned = re.sub(
        r"(?im)^(Platform|Order Status|Support Ticket|SLA Policy|Original Message|Automated Message|Do not reply below this line|Ticket ID):.*$",
        " ",
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    cleaned = cleaned.strip()

    stripped_chars = max(0, len(original.strip()) - len(cleaned))
    return cleaned, stripped_chars


def detect_buyer_language_detail(raw_body: str) -> dict[str, Any]:
    """
    先清洗系统注入块，再判定买家真实主导语种（de/fr/es/it/zh/ja/en）。
    返回详细诊断字典，便于审计和面试展示防误判效果。
    """
    cleaned, stripped_chars = strip_system_blocks(raw_body)
    lower = cleaned.lower()

    # 优先检测东亚字符（中文 / 日文假名）
    if re.search(r"[\u3040-\u30ff]", cleaned):
        return {
            "lang": "ja",
            "cleaned_body": cleaned,
            "stripped_chars": stripped_chars,
            "confidence": 0.96,
            "detector_mode": "script_rule",
        }
    if len(re.findall(r"[\u4e00-\u9fff]", cleaned)) >= 2:
        return {
            "lang": "zh",
            "cleaned_body": cleaned,
            "stripped_chars": stripped_chars,
            "confidence": 0.96,
            "detector_mode": "script_rule",
        }

    tokens = set(re.findall(r"[a-zäöüßéèêàçùîôœñáéíóúì]+", lower))
    best_lang = "en"
    best_score = 0
    scores: dict[str, int] = {}

    for lang, sig in _LANG_SIGNATURES.items():
        word_hits = len(tokens & sig["words"]) * 3
        char_hits = sum(1 for ch in lower if ch in sig["chars"]) * 2
        score = word_hits + char_hits
        scores[lang] = score
        if score > best_score:
            best_score = score
            best_lang = lang

    if best_score >= 3:
        conf = round(min(0.98, 0.72 + best_score * 0.02), 2)
        return {
            "lang": best_lang,
            "cleaned_body": cleaned,
            "stripped_chars": stripped_chars,
            "confidence": conf,
            "detector_mode": "lexicon_diacritic_guard",
            "scores": scores,
        }

    return {
        "lang": "en",
        "cleaned_body": cleaned,
        "stripped_chars": stripped_chars,
        "confidence": 0.85 if cleaned else 0.50,
        "detector_mode": "lexicon_diacritic_guard",
        "scores": scores,
    }


def detect_buyer_language(raw_body: str) -> tuple[str, str]:
    """兼容简洁签名，返回 (lang_code, cleaned_body)。"""
    detail = detect_buyer_language_detail(raw_body)
    return detail["lang"], detail["cleaned_body"]


def _tokenize_multilingual(text: str) -> list[str]:
    lower = (text or "").lower()
    latin = re.findall(r"[a-z0-9äöüßéèêàçùîôœñáéíóúì]+", lower)
    zh_chars = re.findall(r"[\u4e00-\u9fff]", lower)
    zh_bigrams = [zh_chars[i] + zh_chars[i + 1] for i in range(len(zh_chars) - 1)]
    return latin + zh_chars + zh_bigrams


def _cosine_dense(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class IsolatedKnowledgeBase:
    """
    按 store_id + category 硬隔离的售后知识库检索器。
    支持：
    - 可选 ChromaDB 向量存储（若已安装且开启 use_chromadb=True）
    - 可插拔 dense_encoder（如本地 ONNX/SentenceTransformer BAAI/bge-m3）
    - 默认 0.7 BM25 + 0.3 向量余弦混合检索（零外部依赖、零 API 费）
    """

    def __init__(
        self,
        db_path: str = DEFAULT_MAIL_DB_PATH,
        dense_encoder: Callable[[str], list[float]] | None = None,
        use_chromadb: bool = False,
        chroma_persist_dir: str | None = None,
    ) -> None:
        self.db_path = ensure_mail_db(db_path)
        self.dense_encoder = dense_encoder
        self._chroma_collection: Any = None
        self.backend_name = "sqlite_hybrid_vector"

        if use_chromadb:
            self._try_init_chromadb(chroma_persist_dir)

    def _try_init_chromadb(self, persist_dir: str | None) -> None:
        try:
            import chromadb  # type: ignore

            client = (
                chromadb.PersistentClient(path=persist_dir)
                if persist_dir
                else chromadb.EphemeralClient()
            )
            self._chroma_collection = client.get_or_create_collection(name="mail_support_isolated_kb")
            self.backend_name = "chromadb_bge_m3" if callable(self.dense_encoder) else "chromadb_default"
            self._sync_sqlite_to_chroma()
        except Exception:
            self._chroma_collection = None
            self.backend_name = (
                "sqlite_hybrid_bge_m3" if callable(self.dense_encoder) else "sqlite_hybrid_vector"
            )

    def _sync_sqlite_to_chroma(self) -> None:
        if self._chroma_collection is None:
            return
        articles = list_kb_articles(db_path=self.db_path)
        if not articles:
            return
        ids = [str(a["id"]) for a in articles]
        docs = [f"{a['title']}\n{a['content']}" for a in articles]
        metas = [
            {"store_id": a["store_id"], "category": a["category"], "lang": a["lang"], "title": a["title"]}
            for a in articles
        ]
        if callable(self.dense_encoder):
            embeddings = [self.dense_encoder(d) for d in docs]
            self._chroma_collection.upsert(ids=ids, documents=docs, metadatas=metas, embeddings=embeddings)
        else:
            self._chroma_collection.upsert(ids=ids, documents=docs, metadatas=metas)

    def search(
        self,
        store_id: str,
        category: str,
        query_text: str,
        top_k: int = 2,
    ) -> list[dict[str, Any]]:
        """强制按 store_id + category 硬隔离检索，绝不允许跨店/跨品类召回。"""
        if self._chroma_collection is not None:
            return self._search_chroma(store_id=store_id, category=category, query_text=query_text, top_k=top_k)

        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                """
                SELECT id, store_id, category, lang, title, content, updated_at
                FROM kb_articles
                WHERE store_id = ? AND category = ?
                """,
                (store_id, category),
            ).fetchall()
            if not rows:
                return []

            docs_tokens = [_tokenize_multilingual(f"{r['title']} {r['content']}") for r in rows]
            q_tokens = _tokenize_multilingual(query_text)
            n_docs = len(rows)
            avg_dl = (sum(len(t) for t in docs_tokens) / n_docs) or 1.0

            df: Counter[str] = Counter()
            for toks in docs_tokens:
                for tok in set(toks):
                    df[tok] += 1
            idf = {tok: math.log((n_docs - freq + 0.5) / (freq + 0.5) + 1.0) for tok, freq in df.items()}

            # 1) BM25 词法打分
            bm25_raw: list[float] = []
            for toks in docs_tokens:
                tf = Counter(toks)
                dl = len(toks) or 1
                s = 0.0
                for tok in q_tokens:
                    if tok not in tf:
                        continue
                    freq = tf[tok]
                    s += idf.get(tok, 0.5) * (freq * 2.5) / (freq + 1.5 * (0.25 + 0.75 * dl / avg_dl))
                bm25_raw.append(s)
            max_bm25 = max(bm25_raw) or 1.0

            # 2) 向量余弦打分（支持 bge-m3 dense_encoder 或离线 TF-IDF 余弦）
            if callable(self.dense_encoder):
                q_emb = self.dense_encoder(query_text)
                vec_raw = [
                    max(0.0, _cosine_dense(q_emb, self.dense_encoder(f"{r['title']} {r['content']}")))
                    for r in rows
                ]
                backend_tag = "sqlite_hybrid_bge_m3"
            else:
                q_tf = Counter(q_tokens)
                vec_raw = []
                for toks in docs_tokens:
                    d_tf = Counter(toks)
                    dot = sum(
                        (q_tf[t] * idf.get(t, 1.0)) * (d_tf[t] * idf.get(t, 1.0))
                        for t in q_tf
                        if t in d_tf
                    )
                    qn = math.sqrt(sum((f * idf.get(t, 1.0)) ** 2 for t, f in q_tf.items()))
                    dn = math.sqrt(sum((f * idf.get(t, 1.0)) ** 2 for t, f in d_tf.items()))
                    vec_raw.append(dot / (qn * dn) if qn > 0 and dn > 0 else 0.0)
                backend_tag = "sqlite_hybrid_vector"
            max_vec = max(vec_raw) or 1.0

            scored: list[dict[str, Any]] = []
            for idx, r in enumerate(rows):
                lex_norm = bm25_raw[idx] / max_bm25
                vec_norm = vec_raw[idx] / max_vec
                hybrid = round(0.7 * lex_norm + 0.3 * vec_norm + 0.01, 4)
                scored.append(
                    {
                        **dict(r),
                        "score": hybrid,
                        "lexical_score": round(lex_norm, 4),
                        "vector_score": round(vec_norm, 4),
                        "backend": backend_tag,
                    }
                )
            scored.sort(key=lambda x: x["score"], reverse=True)
            return scored[:top_k]
        finally:
            conn.close()

    def _search_chroma(self, store_id: str, category: str, query_text: str, top_k: int) -> list[dict[str, Any]]:
        where_filter = {"$and": [{"store_id": store_id}, {"category": category}]}
        if callable(self.dense_encoder):
            res = self._chroma_collection.query(
                query_embeddings=[self.dense_encoder(query_text)],
                n_results=top_k,
                where=where_filter,
            )
        else:
            res = self._chroma_collection.query(
                query_texts=[query_text],
                n_results=top_k,
                where=where_filter,
            )
        ids = (res.get("ids") or [[]])[0]
        docs = (res.get("documents") or [[]])[0]
        metas = (res.get("metadatas") or [[]])[0]
        dists = (res.get("distances") or [[]])[0]
        hits: list[dict[str, Any]] = []
        for idx, doc_id in enumerate(ids):
            meta = metas[idx] if idx < len(metas) else {}
            doc_str = docs[idx] if idx < len(docs) else ""
            lines = doc_str.splitlines()
            title = meta.get("title") or (lines[0] if lines else "")
            content = "\n".join(lines[1:]) if len(lines) > 1 else doc_str
            dist = float(dists[idx]) if idx < len(dists) else 0.5
            hits.append(
                {
                    "id": int(doc_id) if str(doc_id).isdigit() else doc_id,
                    "store_id": meta.get("store_id", store_id),
                    "category": meta.get("category", category),
                    "lang": meta.get("lang", "en"),
                    "title": title,
                    "content": content,
                    "score": round(1.0 / (1.0 + max(0.0, dist)), 4),
                    "backend": self.backend_name,
                }
            )
        return hits

    def upsert_article(
        self,
        store_id: str,
        category: str,
        lang: str,
        title: str,
        content: str,
    ) -> dict[str, Any]:
        article = upsert_kb_article(
            store_id=store_id,
            category=category,
            lang=lang,
            title=title,
            content=content,
            db_path=self.db_path,
        )
        if self._chroma_collection is not None:
            doc = f"{article['title']}\n{article['content']}"
            meta = {
                "store_id": article["store_id"],
                "category": article["category"],
                "lang": article["lang"],
                "title": article["title"],
            }
            if callable(self.dense_encoder):
                self._chroma_collection.upsert(
                    ids=[str(article["id"])],
                    documents=[doc],
                    metadatas=[meta],
                    embeddings=[self.dense_encoder(doc)],
                )
            else:
                self._chroma_collection.upsert(
                    ids=[str(article["id"])],
                    documents=[doc],
                    metadatas=[meta],
                )
        article["hot_reloaded"] = True
        article["backend"] = self.backend_name
        return article


def search_isolated_kb(
    store_id: str,
    category: str,
    query_text: str,
    top_k: int = 2,
    db_path: str = DEFAULT_MAIL_DB_PATH,
    dense_encoder: Callable[[str], list[float]] | None = None,
) -> list[dict[str, Any]]:
    kb = IsolatedKnowledgeBase(db_path=db_path, dense_encoder=dense_encoder)
    return kb.search(store_id=store_id, category=category, query_text=query_text, top_k=top_k)


def upsert_kb_article(
    store_id: str,
    category: str,
    lang: str,
    title: str,
    content: str,
    db_path: str = DEFAULT_MAIL_DB_PATH,
) -> dict[str, Any]:
    """在线编辑/新增隔离知识库并立即热更新生效。"""
    ensure_mail_db(db_path)
    now = utc_now_str()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        cur = conn.cursor()
        existing = cur.execute(
            "SELECT id FROM kb_articles WHERE store_id = ? AND category = ? AND title = ?",
            (store_id, category, title),
        ).fetchone()
        if existing:
            cur.execute(
                "UPDATE kb_articles SET lang = ?, content = ?, updated_at = ? WHERE id = ?",
                (lang, content, now, existing["id"]),
            )
            art_id = existing["id"]
        else:
            cur.execute(
                "INSERT INTO kb_articles (store_id, category, lang, title, content, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (store_id, category, lang, title, content, now),
            )
            art_id = cur.lastrowid
        conn.commit()
        return dict(cur.execute("SELECT * FROM kb_articles WHERE id = ?", (art_id,)).fetchone())
    finally:
        conn.close()


def list_kb_articles(
    store_id: str | None = None,
    category: str | None = None,
    db_path: str = DEFAULT_MAIL_DB_PATH,
) -> list[dict[str, Any]]:
    ensure_mail_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        sql = "SELECT * FROM kb_articles WHERE 1=1"
        params: list[Any] = []
        if store_id:
            sql += " AND store_id = ?"
            params.append(store_id)
        if category:
            sql += " AND category = ?"
            params.append(category)
        sql += " ORDER BY id DESC"
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()
