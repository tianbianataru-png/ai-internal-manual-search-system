from app.services.highlight_service import find_highlights

TEXT = "型番XR-200のフィルターは3か月ごとに交換します。交換時は電源を切ってください。保証期間は1年です。"


def _texts(answer, ref=None, text=TEXT):
    return [text[a:b] for a, b in find_highlights(answer, text, ref)]


def test_highlights_only_supporting_sentences():
    assert _texts("フィルターは3か月ごとに交換します。[1]", 1) == ["型番XR-200のフィルターは3か月ごとに交換します。"]


def test_multiple_sentences_in_order():
    got = _texts("フィルターは3か月ごとに交換します。[1]交換時は電源を切ってください。[1]", 1)
    assert got == ["型番XR-200のフィルターは3か月ごとに交換します。", "交換時は電源を切ってください。"]


def test_no_highlight_when_unrelated():
    assert _texts("社食は11時から営業しています。", None) == []


def test_only_sentences_citing_this_ref_are_used():
    answer = "保証期間は1年です。[2] フィルターは3か月ごとに交換します。[1]"
    assert _texts(answer, 2) == ["保証期間は1年です。"]
    assert _texts(answer, 1) == ["型番XR-200のフィルターは3か月ごとに交換します。"]


def test_falls_back_to_whole_answer_without_citation():
    assert _texts("保証期間は1年です。", 1) == ["保証期間は1年です。"]


def test_short_accidental_overlap_is_ignored():
    assert _texts("1年", None, "年は1つです。") == []


def test_empty_inputs():
    assert find_highlights("", TEXT) == [] and find_highlights("回答", "") == []
