"""回答の根拠のハイライト: 出典の文章のうち、回答の内容に対応する部分(文)を特定する。

AIを追加で呼ばず、文字2-gram(検索と同じ分け方)の重なりだけで判定する(料金がかからず、結果が毎回同じ)。
ハイライトは出典の文章(text)の文字位置 [開始, 終了) の組で返す。画面はその部分を強調表示する。
"""
import re

from app.services.search_service import tokenize

_SENTENCE = re.compile(r"[^。！？!?\n]+[。！？!?]*(?:\[\d+\])*")  # 文末の引用番号 [1] は、その文に含める
_CITE = re.compile(r"\[(\d+)\]")

MIN_OVERLAP = 0.45  # 出典の文の2-gramのうち、回答に含まれる割合がこれ以上なら根拠とみなす
MIN_SHARED = 3  # 共通する2-gramがこれ未満(短い文の偶然の一致)は根拠としない
MAX_PER_SOURCE = 3  # 1つの出典で強調する文の最大数


def _sentences(text: str) -> list[tuple[int, int]]:
    """text を文に分け、(開始, 終了) の位置を返す(前後の空白は除く)。"""
    out = []
    for m in _SENTENCE.finditer(text):
        raw = m.group(0)
        start = m.start() + (len(raw) - len(raw.lstrip()))
        end = m.start() + len(raw.rstrip())
        if end > start:
            out.append((start, end))
    return out


def _answer_part_for(answer: str, ref: int | None) -> str:
    """回答のうち、出典 [ref] を引用している文だけを(引用番号を除いて)つなぐ。
    引用している文が見つからなければ、回答全体を使う。"""
    if ref is not None:
        cited = [answer[s:e] for s, e in _sentences(answer) if ref in {int(n) for n in _CITE.findall(answer[s:e])}]
        if cited:
            return _CITE.sub("", " ".join(cited))
    return _CITE.sub("", answer)


def find_highlights(answer: str, source_text: str, ref: int | None = None) -> list[list[int]]:
    """出典の文章の中で、回答の根拠になっている文の位置 [[開始, 終了], ...](先頭から順)。"""
    ans_tokens = set(tokenize(_answer_part_for(answer, ref)))
    if not ans_tokens:
        return []
    scored = []
    for start, end in _sentences(source_text):
        toks = set(tokenize(source_text[start:end]))
        if not toks:
            continue
        shared = len(toks & ans_tokens)
        score = shared / len(toks)
        if shared >= MIN_SHARED and score >= MIN_OVERLAP:
            scored.append((score, start, end))
    best = sorted(scored, key=lambda x: -x[0])[:MAX_PER_SOURCE]
    return [[s, e] for _, s, e in sorted(best, key=lambda x: x[1])]
