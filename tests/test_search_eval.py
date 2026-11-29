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
