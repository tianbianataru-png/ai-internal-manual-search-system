"""検索精度の評価。「質問」と「正解に含まれるべき文言」のセットで、検索方式ごとの精度を数値にする。

評価セット(JSON)の形式:
  [
    {"question": "XR-200の交換方法は?", "expect": ["XR-200", "フィルター"]},   # 全部の文言を含むチャンクが検索結果にあれば正解
    {"question": "社長の誕生日は?", "expect": []}                              # 資料にない質問。何も返らなければ正解
    {"question": "...", "expect": ["..."], "manual_id": 3}                   # 任意: 検索対象を1つのマニュアルに絞る
  ]
正解は「チャンクの文章に文言が含まれるか」で判定する(チャンク分割を変えても評価セットを作り直さなくてよい)。
"""
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from app.db import vector_store
from app.config import get_settings
from app.services import query_expansion, rerank_service, search_service
from app.services.qa_service import MAX_DISTANCE, TOP_K

DEFAULT_DISTANCES = (0.4, 0.5, 0.6, 0.7, 0.8)


class EvalSetError(Exception):
    """評価セットの形式が不正なとき。"""


def load_cases(path: Path) -> list[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise EvalSetError(f"評価セットを読み込めません: {e}") from e
    if not isinstance(data, list) or not data:
        raise EvalSetError("評価セットは、1件以上の質問を含むJSON配列にしてください。")
    for i, c in enumerate(data, start=1):
        if not isinstance(c, dict) or not str(c.get("question", "")).strip():
            raise EvalSetError(f"{i}件目: question がありません。")
        exp = c.get("expect")
        if not isinstance(exp, list) or not all(isinstance(x, str) and x for x in exp):
            raise EvalSetError(f"{i}件目: expect は文字列のリスト(資料にない質問は空リスト)にしてください。")
    return data


def _rank_of_answer(hits: list[dict], expect: list[str]) -> int | None:
    """正解(expect を全部含む)チャンクの順位(1始まり)。なければ None。"""
    for rank, h in enumerate(hits, start=1):
        text = search_service._normalize(h["text"])
        if all(search_service._normalize(e) in text for e in expect):
            return rank
    return None


@dataclass
class Score:
    name: str
    answerable: int = 0
    found: int = 0  # 検索結果のどこかに正解があった数
    top1: int = 0
    rr_sum: float = 0.0  # 逆順位の合計(MRR用)
    unanswerable: int = 0
    false_positive: int = 0  # 資料にない質問なのに何か返した数
    misses: list[str] = field(default_factory=list)

    def add(self, question: str, expect: list[str], hits: list[dict]) -> None:
        if not expect:
            self.unanswerable += 1
            if hits:
                self.false_positive += 1
            return
        self.answerable += 1
        rank = _rank_of_answer(hits, expect)
        if rank is None:
            self.misses.append(question)
            return
        self.found += 1
        self.top1 += rank == 1
        self.rr_sum += 1 / rank

    @property
    def hit_rate(self) -> float:
        return self.found / self.answerable if self.answerable else 0.0

    @property
    def top1_rate(self) -> float:
        return self.top1 / self.answerable if self.answerable else 0.0

    @property
    def mrr(self) -> float:
        return self.rr_sum / self.answerable if self.answerable else 0.0

    @property
    def fp_rate(self) -> float:
        return self.false_positive / self.unanswerable if self.unanswerable else 0.0


def evaluate(
    cases: list[dict],
    embed: Callable[[str], list[float]],
    distances: tuple[float, ...] = DEFAULT_DISTANCES,
    top_k: int = TOP_K,
    rerank: bool = False,
    expand: bool = False,
    embed_many: Callable[[list[str]], list[list[float]]] | None = None,
) -> list[Score]:
    """方式 × MAX_DISTANCE ごとのスコアを返す。質問のベクトル化は1質問につき1回だけ。
    expand=True なら(embed_many が必要)、質問の言い換えも使った検索(+リランキングも測るなら併用)を測る。
    rerank=True なら、現在の設定(MAX_DISTANCE)で「ハイブリッド+リランキング」も測る(1質問につきAI呼び出しが1回かかる)。"""
    scores: dict[str, Score] = {}

    def score(name: str) -> Score:
        return scores.setdefault(name, Score(name))

    for c in cases:
        q, expect, mid = c["question"].strip(), c["expect"], c.get("manual_id")
        vec = embed(q)
        pool = vector_store.get_all(manual_id=mid)
        kw = search_service.keyword_search(q, pool)[:top_k]
        score("キーワードのみ").add(q, expect, kw)
        vec_hits = vector_store.search(vec, top_k=top_k, manual_id=mid)
        for d in distances:
            score(f"ベクトルのみ  距離<={d}").add(q, expect, [h for h in vec_hits if h["distance"] <= d])
            hy = search_service.hybrid_search(vec, q, top_k=top_k, max_distance=d, manual_id=mid)
            score(f"ハイブリッド  距離<={d}").add(q, expect, hy)
        pool = max(top_k, get_settings().rerank_candidates)
        if rerank:
            cand = search_service.hybrid_search(vec, q, top_k=pool, max_distance=MAX_DISTANCE, manual_id=mid)
            score(f"ハイブリッド+リランク 距離<={MAX_DISTANCE}").add(q, expect, rerank_service.rerank(q, cand, top_k))
        if expand and embed_many:
            texts = [q, *query_expansion.expand(q)]
            qs = list(zip(texts, embed_many(texts)))
            wide = search_service.multi_hybrid_search(qs, top_k=pool if rerank else top_k, max_distance=MAX_DISTANCE, manual_id=mid)
            if rerank:
                score(f"ハイブリッド+言い換え+リランク 距離<={MAX_DISTANCE}").add(q, expect, rerank_service.rerank(q, wide, top_k))
            else:
                score(f"ハイブリッド+言い換え 距離<={MAX_DISTANCE}").add(q, expect, wide)
    return list(scores.values())


def format_report(scores: list[Score], current_distance: float = MAX_DISTANCE) -> str:
    a, u = scores[0].answerable, scores[0].unanswerable
    lines = [
        f"評価した質問: 答えがある {a}件 / 資料にない {u}件(上位{TOP_K}件で判定。現在の設定は距離<={current_distance})",
        "",
        f"{'方式':<22}{'ヒット率':>8}{'1位':>8}{'MRR':>8}{'誤検出':>8}",
    ]
    for s in scores:
        fp = f"{s.fp_rate:>8.0%}" if s.unanswerable else f"{'-':>8}"
        lines.append(f"{s.name:<{22 - _wide(s.name)}}{s.hit_rate:>8.0%}{s.top1_rate:>8.0%}{s.mrr:>8.2f}{fp}")
    lines += [
        "",
        "ヒット率: 正解が上位に1件でも入った割合 / 1位: 正解が先頭だった割合 / MRR: 正解の順位の良さ(1.0が最良)",
        "誤検出: 資料にない質問なのに何か返してしまった割合(低いほど良い)",
    ]
    best = next((s for s in scores if s.name.startswith("ハイブリッド  ") and f"<={current_distance}" in s.name), None)
    if best and best.misses:
        lines += ["", f"現在の設定で正解が見つからなかった質問({len(best.misses)}件):"] + [f"  - {m}" for m in best.misses]
    return "\n".join(lines)


def baseline_from_scores(scores: list[Score]) -> dict:
    """基準値(JSON保存用)。方式ごとの数値と、評価した質問数を持つ。"""
    return {
        "answerable": scores[0].answerable,
        "unanswerable": scores[0].unanswerable,
        "methods": {
            s.name: {"hit_rate": s.hit_rate, "top1_rate": s.top1_rate, "mrr": s.mrr, "fp_rate": s.fp_rate}
            for s in scores
        },
    }


def save_baseline(scores: list[Score], path: Path) -> None:
    Path(path).write_text(json.dumps(baseline_from_scores(scores), ensure_ascii=False, indent=2), encoding="utf-8")


def load_baseline(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise EvalSetError(f"基準値を読み込めません: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("methods"), dict) or not data["methods"]:
        raise EvalSetError("基準値の形式が不正です(--save-baseline で作り直してください)。")
    return data


_METRICS = (("hit_rate", "ヒット率", True), ("top1_rate", "1位", True), ("mrr", "MRR", True), ("fp_rate", "誤検出", False))


def compare_baseline(
    scores: list[Score], baseline: dict, tolerance: float = 0.05, current_distance: float = MAX_DISTANCE
) -> tuple[list[str], list[str]]:
    """基準値と比べる。戻り値は (悪化した項目, 補足メッセージ)。
    比べるのは「現在の設定(距離<=current_distance)の方式」と「キーワードのみ」だけ。
    距離しきい値の比較表のほかの行は参考値なので、悪化とは見なさない。
    tolerance 以内の変動は許容(質問が少ないと1問で数値が大きく動くため)。"""
    notes: list[str] = []
    regress: list[str] = []
    base = baseline["methods"]
    cur = scores[0]
    if (baseline.get("answerable"), baseline.get("unanswerable")) != (cur.answerable, cur.unanswerable):
        notes.append(
            f"評価セットの質問数が基準値と違います(基準値: 答えがある{baseline.get('answerable')}件/資料にない{baseline.get('unanswerable')}件)。"
            "評価セットを変えたときは --save-baseline で基準値を作り直してください。"
        )
    compared = 0
    for s in scores:
        if not (s.name == "キーワードのみ" or f"<={current_distance}" in s.name):
            continue
        b = base.get(s.name)
        if b is None:
            notes.append(f"基準値にない方式のため比較しません: {s.name.strip()}")
            continue
        compared += 1
        for key, label, higher_better in _METRICS:
            if key == "fp_rate" and not s.unanswerable:
                continue
            now, was = getattr(s, key), b.get(key, 0.0)
            diff = (was - now) if higher_better else (now - was)
            if diff > tolerance + 1e-9:
                fmt = "{:.2f}" if key == "mrr" else "{:.0%}"
                regress.append(f"{s.name.strip()} の{label}: {fmt.format(was)} → {fmt.format(now)}")
    if not compared:
        notes.append("基準値と比べられる方式がありません(距離のしきい値や --rerank/--expand が基準値と違う可能性があります)。")
    return regress, notes


def _wide(s: str) -> int:
    """全角文字の数(表示幅を揃えるため)。"""
    return sum(1 for ch in s if ord(ch) > 0x7F)
