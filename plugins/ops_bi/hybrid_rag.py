"""
本地零 API 费用混合检索 RAG 引擎（0.7 BM25 词法 + 0.3 向量余弦相似度）。

架构说明：
- 0.7 词法（BM25）：精准命中业务专有名词、阈值数字（如 ACOS、120 天、WMS、退货率）；
- 0.3 向量（可插拔 ONNX bge-m3 编码器 / 离线 TF-IDF 余弦兜底）：捕获语义相近问法，零嵌入 API 费。
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_SOP_PATH = os.path.join(PROJECT_ROOT, "data", "company_sop.md")


def _tokenize(text: str) -> list[str]:
    text = text.lower()
    en_tokens = re.findall(r"[a-z0-9]+(?:\.[0-9]+)?%?", text)
    zh_chars = re.findall(r"[\u4e00-\u9fff]", text)
    zh_bigrams = [zh_chars[i] + zh_chars[i + 1] for i in range(len(zh_chars) - 1)]
    return en_tokens + zh_chars + zh_bigrams


@dataclass
class DocChunk:
    chunk_id: str
    title: str
    content: str
    tokens: list[str]
    embedding: list[float] | None = None


def _cosine_dense(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class HybridLocalRAG:
    """0.7 词法 + 0.3 向量混合检索器（支持无缝注入本地 ONNX bge-m3 编码器）。"""

    def __init__(
        self,
        doc_path: str = DEFAULT_SOP_PATH,
        lexical_weight: float = 0.7,
        vector_weight: float = 0.3,
        dense_encoder: Callable[[str], list[float]] | None = None,
    ) -> None:
        self.doc_path = doc_path
        self.lexical_weight = lexical_weight
        self.vector_weight = vector_weight
        self.dense_encoder = dense_encoder
        self.chunks: list[DocChunk] = []
        self.idf: dict[str, float] = {}
        self.avg_dl: float = 1.0
        self._load_and_index()

    def _load_and_index(self) -> None:
        if not os.path.exists(self.doc_path):
            return
        with open(self.doc_path, "r", encoding="utf-8") as f:
            raw = f.read()

        sections = re.split(r"(?m)^##\s+", raw)
        self.chunks = []
        for idx, sec in enumerate(sections):
            sec = sec.strip()
            if not sec or sec.startswith("# "):
                continue
            lines = sec.splitlines()
            title = lines[0].strip()
            body = "\n".join(lines[1:]).strip()
            full_text = f"{title}\n{body}"
            emb = self.dense_encoder(full_text) if callable(self.dense_encoder) else None
            self.chunks.append(
                DocChunk(
                    chunk_id=f"sop-{idx}",
                    title=title,
                    content=body,
                    tokens=_tokenize(full_text),
                    embedding=emb,
                )
            )

        n_docs = len(self.chunks)
        if n_docs == 0:
            return
        self.avg_dl = sum(len(c.tokens) for c in self.chunks) / n_docs
        df: Counter[str] = Counter()
        for c in self.chunks:
            for tok in set(c.tokens):
                df[tok] += 1
        self.idf = {tok: math.log((n_docs - freq + 0.5) / (freq + 0.5) + 1.0) for tok, freq in df.items()}

    def _bm25_score(self, query_tokens: list[str], chunk: DocChunk, k1: float = 1.5, b: float = 0.75) -> float:
        tf = Counter(chunk.tokens)
        dl = len(chunk.tokens) or 1
        score = 0.0
        for tok in query_tokens:
            if tok not in tf:
                continue
            idf = self.idf.get(tok, 0.0)
            freq = tf[tok]
            score += idf * (freq * (k1 + 1)) / (freq + k1 * (1 - b + b * dl / self.avg_dl))
        return score

    def _cosine_tfidf_score(self, query_tokens: list[str], chunk: DocChunk) -> float:
        q_tf = Counter(query_tokens)
        d_tf = Counter(chunk.tokens)
        dot = 0.0
        q_norm = 0.0
        d_norm = 0.0
        for tok, freq in q_tf.items():
            w = freq * self.idf.get(tok, 1.0)
            q_norm += w * w
            if tok in d_tf:
                dot += w * (d_tf[tok] * self.idf.get(tok, 1.0))
        for tok, freq in d_tf.items():
            w = freq * self.idf.get(tok, 1.0)
            d_norm += w * w
        if q_norm == 0.0 or d_norm == 0.0:
            return 0.0
        return dot / (math.sqrt(q_norm) * math.sqrt(d_norm))

    def search(self, query: str, top_k: int = 3) -> list[dict[str, Any]]:
        q_tokens = _tokenize(query)
        if not q_tokens or not self.chunks:
            return []

        bm25_raw = [self._bm25_score(q_tokens, c) for c in self.chunks]
        max_bm25 = max(bm25_raw) or 1.0

        if callable(self.dense_encoder):
            q_emb = self.dense_encoder(query)
            vec_raw = [max(0.0, _cosine_dense(q_emb, c.embedding or [])) for c in self.chunks]
            vec_mode = "onnx_dense_cosine"
        else:
            vec_raw = [self._cosine_tfidf_score(q_tokens, c) for c in self.chunks]
            vec_mode = "local_tfidf_cosine"
        max_vec = max(vec_raw) or 1.0

        scored = []
        for idx, c in enumerate(self.chunks):
            lex_norm = bm25_raw[idx] / max_bm25
            vec_norm = vec_raw[idx] / max_vec
            hybrid = round(self.lexical_weight * lex_norm + self.vector_weight * vec_norm, 4)
            scored.append({
                "chunk_id": c.chunk_id,
                "title": c.title,
                "content": c.content,
                "score": hybrid,
                "lexical_score": round(lex_norm, 4),
                "vector_score": round(vec_norm, 4),
                "vector_mode": vec_mode,
            })

        scored.sort(key=lambda x: x["score"], reverse=True)
        return [s for s in scored[:top_k] if s["score"] > 0]
