"""Evaluation Studioの架空データ専用デモ。AWS・実投稿・外部通信を使用しない。"""
from __future__ import annotations

import argparse
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

from evaluation_studio import render
from experiment_selection import build_plan, canonical, digest
from split_pjt04_dataset import DEFAULT_SEED, LANGS, make_outputs

MODEL = "synthetic-offline"
REGION = "offline"


def demo_inputs(split):
    # 公開可能な架空例だけを作成する。予測値・費用・時間も固定の仮想値。
    cases = []
    for positive in (True, False):
        for i in range(10):
            gid = f"demo-{int(positive)}-{i}"
            for lang in sorted(LANGS):
                cases.append({"vars": {
                    "id": f"{gid}-{lang}", "scenario_id": gid,
                    "language": lang, "text": f"Fictional fixture {gid} {lang}",
                    "expected_is_violation": positive, "expected_article": "demo-rule" if positive else "",
                    "category": "架空の境界事例", "degree": "合成",
                }})
    source = yaml.safe_dump(cases, allow_unicode=True).encode("utf-8")
    files, _ = make_outputs(source, DEFAULT_SEED)
    split.mkdir()
    for name, raw in files.items():
        (split / name).write_bytes(raw)
    dev = yaml.safe_load(files["dev.yaml"])
    positive = sorted({c["vars"]["scenario_id"] for c in dev if c["vars"]["expected_is_violation"]})
    negative = sorted({c["vars"]["scenario_id"] for c in dev if not c["vars"]["expected_is_violation"]})
    miss, new_miss = positive[0] + "-ja", positive[1] + "-en"
    wrong_article = positive[2] + "-fr"
    fps = {negative[0] + "-" + lang for lang in LANGS}

    def receipt(selected, *, misses=(), false_positives=(), wrong=(), cost=.001, latency=1):
        items = []
        for case in selected:
            v = case["vars"]
            pid = v["id"]
            pred = (v["expected_is_violation"] and pid not in misses) or pid in false_positives
            items.append({"vars": v, "response": {"output": {
                "is_violation": pred, "article_id": ("other" if pid in wrong else v["expected_article"]) if pred else None,
                "error": None, "method": "Bedrock", "cost_usd": cost, "latency_sec": latency,
                "usage_complete": cost is not None,
                "calls": [{"api": "bedrock", "model": MODEL, "region": REGION, "status": "ok"}],
            }}})
        return canonical({"synthetic": True, "results": {"results": items}})

    baseline = receipt(cases, misses={miss}, false_positives=fps, wrong={wrong_article})
    plan = build_plan(source, split, baseline, MODEL, REGION, evidence_kind="synthetic")
    records = {
        "H02_RULE_COVERAGE": receipt(dev, false_positives=set(sorted(fps)[:3]), cost=.0008, latency=.8),
        "H03_MULTILINGUAL": receipt(dev, misses={new_miss}, cost=.0007, latency=.7),
        "H04_SAFE_BOUNDARIES": receipt(dev, misses={miss}, false_positives=set(sorted(fps)[:2]),
                                      cost=.0004, latency=.5),
        # 欠損費用は0ではなく未確定として表示する。
        "H05_ARTICLE_SELECTION": receipt(dev, misses={miss}, false_positives=fps, cost=None),
    }
    return source, baseline, plan, records, digest(canonical(plan))


def create_demo(output):
    with TemporaryDirectory(prefix="pjt04-studio-synthetic-") as temp:
        split = Path(temp) / "split"
        source, baseline, plan, records, lock = demo_inputs(split)
        return render(source, split, baseline, plan, records, lock, output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    a = parser.parse_args()
    create_demo(a.output)
    print("SYNTHETIC_STUDIO_RENDERED")


if __name__ == "__main__":
    main()
