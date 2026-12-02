"""開発用誤判定診断とペア比較の合成データ試験。実モデルは使わない。"""
import copy
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from diagnose_pjt04 import compare, diagnose, extract_dev, fixed_dev
from split_pjt04_dataset import DEFAULT_SEED, LANGS, make_outputs

MODEL = "amazon.nova-micro-v1:0"
REGION = "ap-northeast-1"


def case(pid, gid, lang, positive=True):
    return {"vars": {"id": pid, "scenario_id": gid, "language": lang,
                      "text": f"synthetic {pid}", "expected_is_violation": positive,
                      "expected_article": "11-xvi" if positive else "",
                      "category": "synthetic category", "degree": "boundary"}}


def receipt(c, got, *, article=None, error=None, model=MODEL):
    return {"vars": copy.deepcopy(c["vars"]), "response": {"output": {
        "is_violation": got, "article_id": article, "error": error,
        "method": "Bedrock", "cost_usd": None, "usage_complete": True,
        "calls": [{"api": "bedrock", "model": model, "region": REGION, "status": "ok"}],
    }}}


def test_metrics_and_review_priority():
    dev = [case("a", "g1", "ja"), case("b", "g2", "en"),
           case("c", "g3", "ja", False), case("d", "g4", "en", False),
           case("e", "g5", "ja"), case("f", "g6", "ja")]
    items = [receipt(dev[0], False), receipt(dev[1], True, article="11-xvi"),
             receipt(dev[2], True), receipt(dev[3], False),
             receipt(dev[4], None, error="unresolved"), receipt(dev[5], True, article="other")]
    report, _ = diagnose(dev, items, MODEL, REGION)
    m = report["overall"]
    assert (m["tp"], m["fn"], m["fp"], m["tn"], m["unresolved_positive"]) == (2, 1, 1, 1, 1)
    assert m["recall_resolved"] == pytest.approx(2/3)
    assert m["recall_conservative"] == 0.5
    assert m["article_accuracy_among_tp"] == 0.5
    assert m["article_recall_all_positive"] == 0.25
    assert [r["issue"] for r in report["review_queue"]] == [
        "fn", "unresolved_positive", "fp", "wrong_article"]
    assert report["language"]["ja"]["positive"] == 3
    assert not report["prediction_complete"]
    assert "synthetic a" not in json.dumps(report)


def test_missing_response_is_unresolved():
    c = case("a", "g1", "ja")
    report, _ = diagnose([c], [{"vars": c["vars"]}], MODEL, REGION)
    assert report["overall"]["unresolved_positive"] == 1
    assert report["overall"]["recall_conservative"] == 0
    assert report["overall"]["recall_resolved"] is None


def test_tag_source_not_receipt():
    c = case("a", "g1", "ja")
    r = receipt(c, False)
    r["vars"]["degree"] = "altered"
    report, _ = diagnose([c], [r], MODEL, REGION)
    assert "boundary" in report["tags"]["degree"]
    assert "altered" not in report["tags"]["degree"]


@pytest.mark.parametrize("kind", ["duplicate", "missing", "unexpected", "label", "model", "region"])
def test_structural_mismatch_rejected(kind):
    c = case("a", "g1", "ja")
    r = receipt(c, True, article="11-xvi")
    items = [r]
    if kind == "duplicate":
        items.append(copy.deepcopy(r))
    elif kind == "missing":
        items.clear()
    elif kind == "unexpected":
        r["vars"]["id"] = "unknown"
    elif kind == "label":
        r["vars"]["expected_is_violation"] = False
    elif kind == "model":
        r["response"]["output"]["calls"][0]["model"] = "wrong"
    elif kind == "region":
        r["response"]["output"]["calls"][0]["region"] = "wrong"
    with pytest.raises(ValueError, match="integrity"):
        diagnose([c], items, MODEL, REGION)


def test_full_receipt_extracts_only_development():
    dev = [case("a", "g1", "ja")]
    other = case("b", "g2", "en")
    items = [receipt(dev[0], False), receipt(other, True)]
    report1, _ = diagnose(dev, extract_dev(dev + [other], dev, items), MODEL, REGION)
    # 未使用分割の応答を破損しても開発用診断内容は変わらない。
    items[1]["response"] = {"output": {"secret": "holdout only"}}
    report2, _ = diagnose(dev, extract_dev(dev + [other], dev, items), MODEL, REGION)
    assert report1 == report2
    assert "holdout only" not in json.dumps(report2)
    with pytest.raises(ValueError, match="coverage"):
        extract_dev(dev + [other], dev, items[:1])


def test_translation_agreement_is_not_accuracy():
    cases = [case(f"{g}-{lang}", g, lang) for g in ("good", "bad", "diff", "missing")
             for lang in sorted(LANGS)]
    items = []
    for c in cases:
        g, lang = c["vars"]["scenario_id"], c["vars"]["language"]
        got = g != "bad" and not (g == "diff" and lang == "ja")
        items.append(receipt(c, None if g == "missing" and lang == "ja" else got,
                             article="11-xvi"))
    report, _ = diagnose(cases, items, MODEL, REGION)
    assert report["translation_groups"] == {
        "parallel_groups": 4, "mixed_groups": 0, "incomplete_groups": 1,
        "all_correct": 1, "all_wrong": 1, "disagreement": 1}


def test_paired_recovery_and_new_errors():
    cases = [case("a", "g1", "ja"), case("b", "g2", "en"),
             case("c", "g3", "ja", False), case("d", "g4", "en", False)]
    base = [receipt(cases[i], v) for i, v in enumerate([False, True, True, False])]
    cand = [receipt(cases[i], v) for i, v in enumerate([True, False, False, True])]
    _, b = diagnose(cases, base, MODEL, REGION)
    _, c = diagnose(cases, cand, MODEL, REGION)
    pair = compare(b, c)
    assert pair["overall"]["recovered_fn"] == pair["overall"]["new_fn"] == 1
    assert pair["overall"]["corrected_fp"] == pair["overall"]["new_fp"] == 1
    assert pair["overall"]["fn_delta"] == 0
    assert pair["language"]["en"]["observed_fn_nonincrease"] is False
    c[0]["outcome"] = "unresolved_positive"
    assert compare(b, c)["overall"]["fn_delta"] is None
    with pytest.raises(ValueError, match="case set"):
        compare(b, c[:-1])


def test_split_is_recomputed_and_frozen(tmp_path):
    cases = [case(f"{i}-{lang}", str(i), lang, i % 2 == 0)
             for i in range(10) for lang in sorted(LANGS)]
    raw = yaml.safe_dump(cases).encode("utf-8")
    files, manifest = make_outputs(raw, DEFAULT_SEED)
    for name, body in files.items():
        (tmp_path / name).write_bytes(body)
    full, dev, actual = fixed_dev(raw, tmp_path)
    assert len(full) == 60 and actual == manifest and dev
    (tmp_path / "dev.yaml").write_bytes(files["test.yaml"])
    with pytest.raises(ValueError, match="frozen split"):
        fixed_dev(raw, tmp_path)
