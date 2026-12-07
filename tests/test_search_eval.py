import json

import pytest

from app.config import get_settings
from app.db import vector_store
from app.services import search_eval
from app.services.search_eval import EvalSetError, evaluate, format_report, load_cases


@pytest.fixture()
def store(tmp_path, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "chroma_dir", tmp_path / "chroma")
    monkeypatch.setattr(vector_store, "_client", None)
    vector_store.add_chunks(
        1, 1,
        ["型番XR-200の交換手順:フィルターを交換します。", "経費精算は毎月25日までに申請します。"],
        [[0.0, 1.0], [0.0, 1.0]],  # どちらもベクトル上は質問([1,0])から遠い。言葉の一致だけが頼り
        [{"filename": "a.txt"}, {"filename": "a.txt"}],
    )
    yield
    monkeypatch.setattr(vector_store, "_client", None)


def test_load_cases_validates(tmp_path):
    p = tmp_path / "e.json"
    p.write_text(json.dumps([{"question": "Q", "expect": ["x"]}]), encoding="utf-8")
    assert load_cases(p)[0]["question"] == "Q"
    p.write_text(json.dumps([{"question": "Q"}]), encoding="utf-8")
    with pytest.raises(EvalSetError):
        load_cases(p)
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(EvalSetError):
        load_cases(p)
    with pytest.raises(EvalSetError):
        load_cases(tmp_path / "none.json")


def test_hybrid_beats_vector_only_on_keyword_question(store):
    cases = [
        {"question": "XR-200の交換方法は?", "expect": ["XR-200", "フィルター"]},
        {"question": "天気予報", "expect": []},
    ]
    scores = {s.name: s for s in evaluate(cases, embed=lambda q: [1.0, 0.0], distances=(0.6,))}
    assert scores["ベクトルのみ  距離<=0.6"].hit_rate == 0.0  # 意味では遠いので取りこぼす
    hy = scores["ハイブリッド  距離<=0.6"]
    assert hy.hit_rate == 1.0 and hy.top1_rate == 1.0 and hy.mrr == 1.0
    assert hy.unanswerable == 1 and hy.false_positive == 0


def test_false_positive_when_unanswerable_returns_hits(store):
    cases = [{"question": "経費精算", "expect": []}]  # 実際は資料にあるので何か返る → 誤検出
    s = evaluate(cases, embed=lambda q: [1.0, 0.0], distances=(0.6,))[0]
    assert s.false_positive == 1 and s.fp_rate == 1.0


def test_report_lists_misses(store):
    cases = [{"question": "存在しない用語ZZZ", "expect": ["ZZZ"]}]
    report = format_report(search_eval.evaluate(cases, embed=lambda q: [1.0, 0.0]), current_distance=0.6)
    assert "ヒット率" in report and "存在しない用語ZZZ" in report


def _scores(store, cases):
    return evaluate(cases, embed=lambda q: [1.0, 0.0], distances=(0.6,))


GOOD = [{"question": "XR-200の交換方法は?", "expect": ["XR-200", "フィルター"]}]
BAD = [{"question": "存在しない用語ZZZ", "expect": ["ZZZ"]}]


def test_baseline_roundtrip_and_no_regression(store, tmp_path):
    scores = _scores(store, GOOD)
    p = tmp_path / "base.json"
    search_eval.save_baseline(scores, p)
    regress, notes = search_eval.compare_baseline(_scores(store, GOOD), search_eval.load_baseline(p), current_distance=0.6)
    assert regress == [] and notes == []


def test_regression_detected_when_accuracy_drops(store, tmp_path):
    p = tmp_path / "base.json"
    search_eval.save_baseline(_scores(store, GOOD), p)
    # 同じ質問数で正解が見つからなくなった状況
    worse = _scores(store, BAD)
    regress, _ = search_eval.compare_baseline(worse, search_eval.load_baseline(p), current_distance=0.6)
    assert any("ハイブリッド" in r and "ヒット率" in r for r in regress)


def test_tolerance_allows_small_drop(store, tmp_path):
    p = tmp_path / "base.json"
    search_eval.save_baseline(_scores(store, GOOD), p)
    worse = _scores(store, BAD)
    regress, _ = search_eval.compare_baseline(worse, search_eval.load_baseline(p), tolerance=1.0, current_distance=0.6)
    assert regress == []


def test_compare_notes_when_nothing_comparable(store, tmp_path):
    p = tmp_path / "base.json"
    search_eval.save_baseline(_scores(store, GOOD), p)
    base = search_eval.load_baseline(p)
    base["methods"] = {"ほかの方式": {"hit_rate": 1, "top1_rate": 1, "mrr": 1, "fp_rate": 0}}
    _, notes = search_eval.compare_baseline(_scores(store, GOOD), base, current_distance=0.6)
    assert any("比べられる方式がありません" in n for n in notes)


def test_load_baseline_rejects_bad_file(tmp_path):
    p = tmp_path / "b.json"
    p.write_text("[]", encoding="utf-8")
    with pytest.raises(EvalSetError):
        search_eval.load_baseline(p)
    with pytest.raises(EvalSetError):
        search_eval.load_baseline(tmp_path / "none.json")


def test_cli_parse():
    from app.eval_search import _parse
    o = _parse(["e.json", "--check", "b.json", "--tolerance", "0.1", "--rerank"])
    assert o["path"] == "e.json" and o["check"] == "b.json" and o["tolerance"] == 0.1 and o["rerank"]
    assert _parse([]) is None and _parse(["e.json", "--check"]) is None and _parse(["e.json", "--bogus"]) is None
    assert _parse(["e.json", "--tolerance", "x"]) is None
