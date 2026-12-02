"""多言語対訳を分離しないデータ分割の回帰試験。すべて合成データ。"""
import copy
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from split_pjt04_dataset import LANGS, SPLITS, allocation, grouped_split, make_outputs


def fixture_cases():
    rows = []
    # 本番と同じグループ形状、本文とIDは独自の合成値。
    for positive, n in ((True, 25), (False, 33)):
        for index in range(n):
            group = f"parallel-{positive}-{index}"
            for lang in sorted(LANGS):
                rows.append({"vars": {"id": f"{group}-{lang}", "scenario_id": group,
                                      "language": lang, "text": f"synthetic {group} {lang}",
                                      "expected_is_violation": positive,
                                      "expected_article": "11-xvi" if positive else ""}})
    for positive in (True, False):
        for index in range(3):
            group = f"mixed-{positive}-{index}"
            rows.append({"vars": {"id": group, "scenario_id": group, "language": "ja+en",
                                  "text": f"synthetic {group}", "expected_is_violation": positive,
                                  "expected_article": "11-xvi" if positive else ""}})
    return rows


def test_group_and_class_preservation():
    cases = fixture_cases()
    parts = grouped_split(cases)
    assert [len(parts[s]) for s in SPLITS] == [212, 74, 68]
    seen = set()
    for rows in parts.values():
        groups = {c["vars"]["scenario_id"] for c in rows}
        assert not seen & groups
        seen |= groups
        for lang in LANGS | {"ja+en"}:
            labels = {c["vars"]["expected_is_violation"] for c in rows
                      if c["vars"]["language"] == lang}
            assert labels == {True, False}
    assert len(seen) == 64
    assert sorted(c["vars"]["id"] for rows in parts.values() for c in rows) == sorted(
        c["vars"]["id"] for c in cases)


def test_order_invariance_and_input_immutable():
    cases = fixture_cases()
    original = copy.deepcopy(cases)
    assert grouped_split(cases) == grouped_split(list(reversed(cases)))
    assert cases == original


@pytest.mark.parametrize("n", range(1, 65))
def test_allocation(n):
    a = allocation(n)
    assert len(a) == 3 and sum(a) == n and min(a) >= 0
    if n >= 3:
        assert min(a) >= 1


@pytest.mark.parametrize("fault", ["duplicate", "missing", "label", "article", "overlap", "language", "bad_bool"])
def test_invalid_input(fault):
    rows = fixture_cases()
    if fault == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif fault == "missing":
        rows.pop(0)
    elif fault == "label":
        rows[0]["vars"]["expected_is_violation"] = False
        rows[0]["vars"]["expected_article"] = ""
    elif fault == "article":
        rows[0]["vars"]["expected_article"] = "other"
    elif fault == "overlap":
        rows[6]["vars"]["text"] = "  " + rows[0]["vars"]["text"] + "   "
    elif fault == "language":
        rows[-1]["vars"]["language"] = "xx+en"
    elif fault == "bad_bool":
        rows[0]["vars"]["expected_is_violation"] = "true"
    with pytest.raises(ValueError):
        grouped_split(rows)


def test_reproducible_manifest_and_no_row_text():
    raw = yaml.safe_dump(fixture_cases(), allow_unicode=True).encode()
    files, m = make_outputs(raw, "fixed")
    assert make_outputs(raw, "fixed") == (files, m)
    assert m["source"]["rows"] == 354
    assert m["source"]["groups"] == 64
    assert "synthetic" not in files["manifest.json"].decode()
    assert all(m["splits"][name]["sha256"] for name in SPLITS)
