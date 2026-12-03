"""ハイブリッド検索: ベクトル検索(意味の近さ)+ キーワード検索(BM25)を RRF で統合する。

ベクトル検索だけだと、型番・固有名詞・専門用語のような「言葉そのものの一致」を取りこぼしやすい。
日本語は単語区切りがないため、キーワード検索は文字2-gram(2文字ずつ)で行う。
"""
import math
import re
import unicodedata
from collections import Counter

from app.db import vector_store

CANDIDATES = 20  # 各方式から取る候補数
RRF_K = 60  # RRF の定数(大きいほど順位差の影響が小さい)
MIN_COVERAGE = 0.5  # キーワード一致とみなす条件: 質問の2-gramのうち(重み付きで)この割合以上が含まれる
BM25_K1 = 1.5
BM25_B = 0.75

_NON_WORD = re.compile(r"[\s\W_]+", re.UNICODE)


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def tokenize(text: str) -> list[str]:
    """文字2-gram(1文字だけの語はそのまま)に分ける。記号・空白は区切りとして扱う。"""
    tokens: list[str] = []
    for word in _NON_WORD.split(_normalize(text)):
        if not word:
            continue
        if len(word) == 1:
            tokens.append(word)
        else:
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
    return tokens


def keyword_search(query: str, docs: list[dict], top_k: int = CANDIDATES) -> list[dict]:
    """docs(text/metadata を持つ辞書のリスト)を BM25 で採点し、一致したものを高い順に返す。"""
    q_tokens = set(tokenize(query))
    if not q_tokens or not docs:
        return []
    # ファイル名も検索対象に含める(「就業規則の有給は?」のように資料名で探す質問のため)
    doc_tokens = [Counter(tokenize(f"{d['metadata'].get('filename', '')} {d['text']}")) for d in docs]
    lengths = [sum(c.values()) for c in doc_tokens]
    avg_len = (sum(lengths) / len(docs)) or 1.0
    n = len(docs)
    idf = {}
    for t in q_tokens:
        # どの文章にも無い語は、言い回しの違いにすぎないので「珍しい語」として重く扱わない(df=1扱い)
        df = max(1, sum(1 for c in doc_tokens if t in c))
        idf[t] = math.log(1 + (n - df + 0.5) / (df + 0.5))
    total_idf = sum(idf.values()) or 1.0

    scored = []
    for d, tf, length in zip(docs, doc_tokens, lengths):
        matched = [t for t in q_tokens if t in tf]
        if not matched:
            continue
        if sum(idf[t] for t in matched) / total_idf < MIN_COVERAGE:
            continue  # たまたま少し重なっただけのものは除く
        score = sum(
            idf[t] * tf[t] * (BM25_K1 + 1) / (tf[t] + BM25_K1 * (1 - BM25_B + BM25_B * length / avg_len))
            for t in matched
        )
        scored.append((score, d))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [d for _, d in scored[:top_k]]


def _key(hit: dict) -> tuple:
    m = hit["metadata"]
    return (m.get("manual_id"), m.get("chunk_index"))


def multi_hybrid_search(
    queries: list[tuple[str, list[float]]],
    top_k: int,
    max_distance: float,
    manual_id: int | None = None,
    manual_ids: list[int] | None = None,
) -> list[dict]:
    """複数の質問文((文章, ベクトル)。先頭が元の質問)でそれぞれハイブリッド検索し、RRF で統合する。
    1件だけなら hybrid_search と同じ。言い換えで見つかった文章も拾える。"""
    if len(queries) == 1:
        text, vec = queries[0]
        return hybrid_search(vec, text, top_k, max_distance, manual_id, manual_ids)
    fused: dict[tuple, dict] = {}
    scores: dict[tuple, float] = {}
    for text, vec in queries:
        hits = hybrid_search(vec, text, CANDIDATES, max_distance, manual_id, manual_ids)
        for rank, h in enumerate(hits):
            k = _key(h)
            if k not in fused or ("distance" in h and h["distance"] < fused[k].get("distance", float("inf"))):
                fused[k] = h
            scores[k] = scores.get(k, 0.0) + 1.0 / (RRF_K + rank + 1)
    ranked = sorted(fused, key=lambda k: scores[k], reverse=True)
    return [fused[k] for k in ranked[:top_k]]


def hybrid_search(
    query_embedding: list[float],
    query_text: str,
    top_k: int,
    max_distance: float,
    manual_id: int | None = None,
    manual_ids: list[int] | None = None,
) -> list[dict]:
    """意味検索とキーワード検索の結果を統合して、上位 top_k 件を返す。
    ベクトル側は max_distance を超えるものを除外。キーワードで一致したものは距離が遠くても残す。"""
    vec_hits = [
        h
        for h in vector_store.search(
            query_embedding, top_k=CANDIDATES, manual_id=manual_id, manual_ids=manual_ids
        )
        if h["distance"] <= max_distance
    ]
    kw_hits = keyword_search(query_text, vector_store.get_all(manual_id=manual_id, manual_ids=manual_ids))

    fused: dict[tuple, dict] = {}
    scores: dict[tuple, float] = {}
    for hits in (vec_hits, kw_hits):
        for rank, h in enumerate(hits):
            k = _key(h)
            fused.setdefault(k, h)
            scores[k] = scores.get(k, 0.0) + 1.0 / (RRF_K + rank + 1)
    # ベクトル側の距離情報を優先して残す(キーワードだけの場合は distance なし)
    for h in vec_hits:
        fused[_key(h)] = h
    ranked = sorted(fused, key=lambda k: scores[k], reverse=True)
    return [fused[k] for k in ranked[:top_k]]
