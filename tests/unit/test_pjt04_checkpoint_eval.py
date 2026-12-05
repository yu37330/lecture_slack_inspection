"""中断・再開、呼出枠、失敗原票、版固定の合成試験。AWS通信は行わない。"""
import json
import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals/promptfoo"))
import checkpoint_eval as cp
from validate_bedrock_run import validate_run


def make_cases(n=4):
    return [{"vars": {"id": f"p{i}", "scenario_id": f"s{i}", "language": "ja",
                      "text": f"synthetic example {i}", "expected_is_violation": bool(i % 2),
                      "expected_article": "11-xiii" if i % 2 else ""}} for i in range(n)]


def fixture_db(tmp_path, *, total=20, n=4, rates=None):
    p = tmp_path / "cases.yaml"
    cases = make_cases(n)
    p.write_text(yaml.safe_dump(cases), encoding="utf-8")
    plan = {"schema": cp.SCHEMA, "evidence_kind": "synthetic", "dataset_path": str(p),
            "dataset_sha256": cp.sha(p.read_bytes()), "engine": {"synthetic": True},
            "model": cp.MODEL, "region": cp.REGION, "max_total_calls": total,
            "rates": rates}
    db = cp.init_db(tmp_path / "checkpoint.sqlite", plan)
    return db, cases, plan


def call(*, fail=False, cached=0, known=True):
    return {"api": "bedrock", "model": cp.MODEL, "region": cp.REGION,
            "status": "error" if fail else "ok", "usage_known": known,
            "in": 100, "out": 10, "cached": cached, "cache_write": 0,
            "request_sha256": "a" * 64}


def result(*, warn=False, calls=None, error=None):
    return {"error": error, "is_violation": warn, "article_id": "11-xiii" if warn else None,
            "method": "Bedrock", "latency_sec": 0.2, "attempts": 1,
            "calls": calls if calls is not None else [call()] * (2 if warn else 1),
            "usage_complete": True, "cost_usd": None, "confidence": 0.8 if warn else 0.2}


def run(db, segment, case, invoke):
    v = case["vars"]
    return cp.guarded_case(db, segment, v["id"], v["text"], invoke)


def forbidden(_):
    pytest.fail("a cached or blocked case must not invoke")


def start(db, cap=10, **kw):
    return cp.start_segment(db, call_cap=cap, confirm_window=True, **kw)


def test_resume_and_cache(tmp_path):
    path, cases, plan = fixture_db(tmp_path)
    with cp.connection(path) as db:
        s = start(db, 3)
        assert run(db, s, cases[0], lambda _: result())["checkpoint_status"] == "SUCCESS"
        assert run(db, s, cases[1], lambda _: result(warn=True))["checkpoint_status"] == "SUCCESS"
        assert run(db, s, cases[2], forbidden)["is_violation"] is None
        assert cp.status(db)["charged_calls"] == 3
        assert cp.status(db)["completed"] == 2
    with cp.connection(path) as db:
        s2 = start(db, 3)
        assert run(db, s2, cases[0], forbidden)["is_violation"] is False
        assert run(db, s2, cases[1], forbidden)["is_violation"] is True
        assert run(db, s2, cases[2], lambda _: result())["checkpoint_status"] == "SUCCESS"
        assert run(db, s2, cases[3], lambda _: result(warn=True))["checkpoint_status"] == "SUCCESS"
        st = cp.status(db)
        assert st["completed"] == 4 and st["attempts"] == 4 and st["charged_calls"] == 6
        assert st["segments"][-1]["status"] == "COMPLETE"
        rows = [{"vars": c["vars"], "response": {"output": run(db, s2, c, forbidden)}} for c in cases]
        assert validate_run(cases, rows, cp.MODEL, cp.REGION)["prediction_complete"]


def test_first_error_stops_and_retry_is_explicit(tmp_path):
    path, cases, plan = fixture_db(tmp_path, rates={"in": 1, "out": 2})
    with cp.connection(path) as db:
        s = start(db)
        failed = result(warn=True, calls=[call(), call(fail=True, known=False)])
        assert run(db, s, cases[1], lambda _: failed)["is_violation"] is None
        assert run(db, s, cases[0], forbidden)["is_violation"] is None
        st = cp.status(db)
        assert st["held"] == 1 and st["charged_calls"] == 2
        assert st["known_tokens"] == 110 and st["known_estimated_usd"] == 0.00012
        assert st["cost_unknown"] and st["usage_unknown"]
        with pytest.raises(ValueError, match="retry-failed"):
            start(db)
        s2 = start(db, retry_failed=True)
        out = run(db, s2, cases[1], lambda _: result(warn=True))
        assert out["attempts"] == 2 and len(out["calls"]) == 4 and out["failed_calls"] == 1
        assert out["cost_usd"] is None and out["usage_complete"] is False
        assert out["is_violation"] is True
        assert cp.status(db)["charged_calls"] == 4
        assert run(db, s2, cases[1], forbidden) == out


def test_interruption_reserves_calls_and_requires_ack(tmp_path):
    path, cases, _ = fixture_db(tmp_path, total=4)
    with cp.connection(path) as db:
        s = start(db)
        def crash(_):
            raise KeyboardInterrupt()
        with pytest.raises(KeyboardInterrupt):
            run(db, s, cases[0], crash)
        assert cp.status(db)["interrupted"] == 1 and cp.status(db)["charged_calls"] == 2
        assert run(db, s, cases[1], forbidden)["is_violation"] is None
        with pytest.raises(ValueError, match="interrupted"):
            start(db)
        with pytest.raises(ValueError, match="acknowledgement"):
            cp.recover(db)
        assert cp.recover(db, acknowledge_unknown=True) == 1
        s2 = start(db, retry_failed=True)
        out = run(db, s2, cases[0], lambda _: result())
        assert out["checkpoint_uncertain_calls"] == 2
        assert out["cost_usd"] is None and out["latency_sec"] is None
        assert run(db, s2, cases[1], forbidden)["error"] == "total call cap"
        assert cp.status(db)["charged_calls"] == 3


@pytest.mark.parametrize("mode", ["token", "cost", "cache"])
def test_soft_thresholds_and_unknown_price(tmp_path, mode):
    path, cases, _ = fixture_db(tmp_path, rates={"in": 1, "out": 2})
    with cp.connection(path) as db:
        s = start(db, **({"token_threshold": 100} if mode == "token" else {"usd_threshold": 0.0001}))
        out = result(calls=[call(cached=10)] if mode == "cache" else None)
        assert run(db, s, cases[0], lambda _: out)["checkpoint_status"] == "SUCCESS"
        assert run(db, s, cases[1], forbidden)["is_violation"] is None
        assert cp.status(db)["completed"] == 1


def test_dataset_and_case_guards(tmp_path):
    path, cases, plan = fixture_db(tmp_path)
    with cp.connection(path) as db:
        with pytest.raises(ValueError, match="authorized"):
            cp.start_segment(db, call_cap=4)
        with pytest.raises(ValueError, match="price"):
            start(db, usd_threshold=0.1)
        s = start(db)
        with pytest.raises(ValueError, match="identity/text"):
            cp.guarded_case(db, s, cases[0]["vars"]["id"], "different", forbidden)
        Path(plan["dataset_path"]).write_text("[]", encoding="utf-8")
        with pytest.raises(ValueError, match="dataset version"):
            run(db, s, cases[0], forbidden)


def test_no_duplicate_concurrent_claim(tmp_path):
    path, cases, _ = fixture_db(tmp_path)
    with cp.connection(path) as db:
        s = start(db)
        def during_call(_):
            with cp.connection(path) as other:
                assert run(other, s, cases[0], forbidden)["is_violation"] is None
                assert run(other, s, cases[1], forbidden)["is_violation"] is None
                with pytest.raises(ValueError, match="interrupted"):
                    start(other)
            return result()
        assert run(db, s, cases[0], during_call)["checkpoint_status"] == "SUCCESS"
        assert cp.status(db)["attempts"] == 1


@pytest.mark.parametrize("bad", [None, {}, {"calls": []}, {"calls": [{"status":"ok"}]}])
def test_missing_evidence_is_held_and_charged(tmp_path, bad):
    path, cases, _ = fixture_db(tmp_path)
    with cp.connection(path) as db:
        s = start(db)
        out = run(db, s, cases[0], lambda _: bad)
        assert out["is_violation"] is None
        assert cp.status(db)["charged_calls"] == 2
        assert cp.status(db)["usage_unknown"]


def test_native_provider_guard_and_synthetic_label(tmp_path, monkeypatch):
    path, cases, plan = fixture_db(tmp_path)
    monkeypatch.setattr(cp, "fingerprint", lambda: plan["engine"])
    monkeypatch.setenv("PJT04_CHECKPOINT_DB", str(path))
    monkeypatch.setattr(cp, "live_invoke", lambda *_: pytest.fail("synthetic plan must not invoke AWS"))
    with cp.connection(path) as db:
        s = start(db)
        run(db, s, cases[0], lambda _: result())
    monkeypatch.setenv("PJT04_CHECKPOINT_SEGMENT", str(s))
    v = cases[0]["vars"]
    out = cp.call_api(v["text"], {}, {"vars": v})["output"]
    assert out["is_violation"] is False and out["method"] == "SyntheticCheckpoint"
    assert out["checkpoint_evidence_kind"] == "synthetic"
    assert not validate_run([cases[0]], [{"vars":v,"response":{"output":out}}],
                            cp.MODEL,cp.REGION)["integrity_pass"]
    bad = dict(cases[1]["vars"], expected_is_violation=False)
    assert cp.call_api(bad["text"], {}, {"vars": bad})["output"]["is_violation"] is None
    with cp.connection(path) as db:
        assert cp.status(db)["segments"][-1]["status"] == "HOLD"
        assert cp.status(db)["attempts"] == 1


def test_old_config_assertions_identical():
    original = yaml.safe_load((Path(cp.__file__).parent / "promptfooconfig.bedrock.yml").read_bytes())
    checkpoint = yaml.safe_load((Path(cp.__file__).parent / "promptfooconfig.checkpoint.yml").read_bytes())
    for key in ("defaultTest", "prompts", "tests"):
        assert original[key] == checkpoint[key]


def test_final_receipt_must_match_checkpoint(tmp_path):
    path, cases, plan = fixture_db(tmp_path, n=2, rates={"in": 1, "out": 2})
    with cp.connection(path) as db:
        with pytest.raises(ValueError, match="synthetic"):
            cp.verify_results(db, b"{}")
        # テスト内のローカル原票のみ。AWSへの実通信を行わない。
        plan["evidence_kind"] = "declared_live"
        db.execute("UPDATE plan SET body=?", (cp.canonical(plan),))
        s = start(db)
        items = []
        for case in cases:
            out = run(db, s, case, lambda _: result(warn=case["vars"]["expected_is_violation"]))
            out["checkpoint_evidence_kind"] = "declared_live"
            out["checkpoint_plan_sha256"] = cp.sha(cp.canonical(plan).encode("utf-8"))
            items.append({"vars": case["vars"], "response": {"output": out}})
        wrap = lambda rows: cp.canonical({"results": {"results": rows}}).encode()
        report = cp.verify_results(db, wrap(items))
        assert report["prediction_complete"] and report["api_calls"] == 3
        assert report["total_cost_usd"] == 0.00036
        with pytest.raises(ValueError, match="incomplete"):
            cp.verify_results(db, wrap(items[:1]))
        items[0]["response"]["output"]["is_violation"] = True
        with pytest.raises(ValueError, match="saved result"):
            cp.verify_results(db, wrap(items))
