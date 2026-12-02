"""読み取り専用Studioの検証。すべて独自の合成入力を使用。"""
import copy
import json
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals" / "promptfoo"))
from evaluation_studio import build_view, html_for, render
from experiment_selection import canonical, digest
from studio_demo import demo_inputs


@pytest.fixture
def inputs(tmp_path):
    split = tmp_path / "split"
    source, baseline, plan, records, lock = demo_inputs(split)
    return source, split, baseline, plan, records, lock


def test_view_recomputes_expected_metrics(inputs):
    v = build_view(*inputs)
    assert v["scope"] == "dev_only" and v["evidence_kind"] == "synthetic"
    assert v["dataset_rows"] == 120 and v["dev_rows"] == 72
    assert v["baseline"]["overall"]["fn"] == 1
    assert v["baseline"]["overall"]["fp"] == 6
    assert v["selection"]["status"] == "HOLD_INCOMPLETE_FAMILY"
    assert v["selection"]["rows"]["H03_MULTILINGUAL"]["status"] == "FAIL"
    assert v["selection"]["rows"]["H05_ARTICLE_SELECTION"]["status"] == "HOLD"
    assert v["selection"]["rows"]["H05_ARTICLE_SELECTION"]["objectives"]["estimated_cost_usd"] is None
    assert set(v["selection"]["observed_frontier"]) == {"H02_RULE_COVERAGE", "H04_SAFE_BOUNDARIES"}
    assert v["selection"]["f1_only_best"] == ["H03_MULTILINGUAL"]
    assert v["comparisons"]["H03_MULTILINGUAL"]["paired"]["overall"]["new_fn"] == 1
    assert v["comparisons"]["H03_MULTILINGUAL"]["statistics"]["overall"]["recall"]["scenario_groups"] == 6


def test_html_escapes_and_omits_private_rows(inputs):
    v = build_view(*inputs)
    v["model"] = '<script>alert("x")</script>'
    html = html_for(v)
    assert "&lt;script&gt;" in html and "<script>" not in html
    assert "Fictional fixture" not in html
    assert "demo-1-0-ja" not in html
    assert "合成デモ・実モデル未測定" in html and "仮想費用 USD" in html
    assert "本採用判断: 未実施" in html

    class Check(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tags = set()
            self.ids = set()
            self.links = []
        def handle_starttag(self, tag, attrs):
            self.tags.add(tag)
            a = dict(attrs)
            if "id" in a:
                self.ids.add(a["id"])
            if "href" in a:
                self.links.append(a["href"])
            assert "src" not in a and not any(k.startswith("on") for k in a)
    p = Check()
    p.feed(html)
    assert not p.tags & {"script", "iframe", "form", "object", "embed"}
    assert all(h.startswith("#") and h[1:] in p.ids for h in p.links)
    assert "default-src 'none'" in html


def test_html_no_unverified_candidate_details(inputs):
    source, split, baseline, plan, records, lock = inputs
    records = dict(records)
    broken = json.loads(records["H02_RULE_COVERAGE"])
    broken["results"]["results"].pop()
    records["H02_RULE_COVERAGE"] = canonical(broken)
    v = build_view(source, split, baseline, plan, records, lock)
    assert v["selection"]["rows"]["H02_RULE_COVERAGE"]["status"] == "INVALID"
    assert "H02_RULE_COVERAGE" not in v["comparisons"]
    assert "HOLD_INCOMPLETE_FAMILY" in html_for(v)


def test_holdout_predictions_are_not_used(inputs):
    source, split, baseline, plan, _, _ = inputs
    import yaml
    dev_ids = {c["vars"]["id"] for c in yaml.safe_load((split / "dev.yaml").read_bytes())}
    raw = json.loads(baseline)
    for item in raw["results"]["results"]:
        if item["vars"]["id"] not in dev_ids:
            item["response"] = {"output": "HOLDOUT-SECRET"}
    raw = canonical(raw)
    from experiment_selection import build_plan
    p = build_plan(source, split, raw, plan["model"], plan["region"], evidence_kind="synthetic")
    v = build_view(source, split, raw, p, {}, digest(canonical(p)))
    initial = build_view(*inputs)
    assert initial["baseline"] == v["baseline"]
    assert initial["hypotheses"] == v["hypotheses"]
    assert "HOLDOUT-SECRET" not in html_for(v)


def test_lock_and_tampered_split_fail_before_write(inputs, tmp_path):
    source, split, baseline, plan, records, lock = inputs
    output = tmp_path / "not-created.html"
    with pytest.raises(ValueError, match="lock"):
        render(source, split, baseline, plan, records, "0"*64, output)
    assert not output.exists()
    (split / "dev.yaml").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="frozen split"):
        render(source, split, baseline, plan, records, lock, output)
    assert not output.exists()


def test_exclusive_output_and_reproducible_html(inputs, tmp_path):
    one = tmp_path / "one.html"
    two = tmp_path / "two.html"
    render(*inputs, one)
    render(*inputs, two)
    assert one.read_bytes() == two.read_bytes()
    with pytest.raises(FileExistsError):
        render(*inputs, one)
    with pytest.raises(ValueError, match="HTML"):
        render(*inputs, tmp_path / "wrong.txt")


def test_cli_from_raw_receipts(inputs, tmp_path):
    source, split, baseline, plan, records, lock = inputs
    ds, b, p, out = (tmp_path / name for name in ("source.yaml", "base.json", "plan.json", "studio.html"))
    ds.write_bytes(source)
    b.write_bytes(baseline)
    p.write_bytes(canonical(plan))
    script = Path(__file__).resolve().parents[2] / "evals/promptfoo/evaluation_studio.py"
    cmd = [sys.executable, str(script), "--dataset", str(ds), "--split", str(split),
           "--baseline", str(b), "--plan", str(p), "--expected-plan-sha256", lock,
           "--output", str(out)]
    for cid, raw in records.items():
        path = tmp_path / (cid + ".json")
        path.write_bytes(raw)
        cmd.extend(["--candidate", cid + "=" + str(path)])
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    assert "STUDIO_RENDERED" in result.stdout
    assert "PJT04 Evaluation Studio" in out.read_text(encoding="utf-8")


def test_demo_cli(tmp_path):
    path = tmp_path / "demo.html"
    script = Path(__file__).resolve().parents[2] / "evals/promptfoo/studio_demo.py"
    result = subprocess.run([sys.executable, str(script), "--output", str(path)],
                            capture_output=True, text=True, encoding="utf-8")
    assert result.returncode == 0, result.stderr
    assert "SYNTHETIC_STUDIO_RENDERED" in result.stdout
    assert "合成デモ・実モデル未測定" in path.read_text(encoding="utf-8")
