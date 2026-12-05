"""運営方針の構造化候補。原文と全条文を保全し、評価用だけに生成する。

現行の判断方針を置き換えたり、ルールベースの自動判定を行ったりしない。
比較先は参照情報であり、警告条件を打ち消す新しい除外条件ではない。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re

import policy_contract as pc
from stress_dev import RULES, rules_digest

DESIGN = Path(__file__).with_name("policy_structure.json")
TARGET = "judge_decision.txt"
CANDIDATE_ID = "P01_STRUCTURED_POLICY"
SCHEMA = "pjt04-policy-structure-v1"


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _ids(items, prefix):
    values = [x["id"] for x in items]
    _require(all(isinstance(x, str) and re.fullmatch(prefix + r"[0-9]{2}", x)
                 for x in values) and len(set(values)) == len(values), "invalid structure IDs")
    return values


def validate_design(design, rules_raw, sources):
    report = pc.inspect_sources(rules_raw, sources)
    _require(design.get("schema") == SCHEMA and design.get("scope") == "dev_only"
             and design.get("state") == "PROPOSED_REVIEW_REQUIRED", "proposal scope required")
    _require(design.get("policy_blob_sha1") == report["policy_blob_sha1"],
             "source policy version mismatch")
    _require(design.get("rule_sha256") == rules_digest(rules_raw), "rule version mismatch")
    groups, safe = design["warn_groups"], design["safe_conditions"]
    _require(isinstance(groups, list) and len(groups) == 4, "four warning groups required")
    _require(isinstance(safe, list) and len(safe) == 6, "six safe conditions required")
    _ids(groups, "W")
    safe_ids = set(_ids(safe, "S"))
    # 原典の見出し単位を保全する。複数条件をANDと解釈し直さない。
    lines = sources[TARGET].splitlines()
    starts = [i for i in report["warn_lines"] if re.match(r"^[1-4]\. ", lines[i-1])]
    expected_groups = [
        [i for i in report["warn_lines"] if a <= i < b]
        for a, b in zip(starts, starts[1:] + [max(report["warn_lines"]) + 1])
    ]
    _require([g["condition_lines"] for g in groups] == expected_groups,
             "warning groups do not preserve source order/coverage")
    for g in groups:
        refs = g["compare_safe"]
        _require(isinstance(refs, list) and refs and len(set(refs)) == len(refs)
                 and set(refs) <= safe_ids, "invalid comparison references")
        guides = g["guide_lines"]
        _require(isinstance(guides, list) and guides and len(set(guides)) == len(guides)
                 and all(type(i) is int and i in report["guide_refs"] for i in guides),
                 "invalid guide references")
        _require(isinstance(g["review_points"], list) and g["review_points"]
                 and all(isinstance(x, str) and x.strip() for x in g["review_points"]),
                 "review points required")
    fallback = design["fallback_line"]
    _require(type(fallback) is int and fallback in report["safe_lines"]
             and lines[fallback-1].startswith("迷う場合:"), "fallback missing")
    _require([x["line"] for x in safe] == [i for i in report["safe_lines"] if i != fallback],
             "safe condition coverage/order mismatch")
    guide = sources["article_guide.txt"].splitlines()
    _require(design["guide_priority_lines"] == [i for i, line in enumerate(guide, 1)
              if line.startswith(("ワークスペース独自", "複数に当たる場合"))],
              "article priority references mismatch")
    return report


def render(design, rules_raw, sources):
    """既存の判定指示は全行保全。整理用IDと参照だけを挿入する一要因の候補。"""
    report = validate_design(design, rules_raw, sources)
    original = sources[TARGET]
    insert = {}
    first = design["warn_groups"][0]["condition_lines"][0]
    insert[first] = [
        "以下のIDと比較先は判断方針の整理用であり、条件の増減や優先順位の変更ではない。",
        "比較先は区別して確認する非警告例であり、自動的な免責や警告条件の取消しではない。",
        "",
    ]
    for group in design["warn_groups"]:
        insert.setdefault(group["condition_lines"][0], []).extend([
            "#### " + group["id"],
            "対照確認先: " + "、".join(group["compare_safe"]),
        ])
    for item in design["safe_conditions"]:
        insert[item["line"]] = ["#### " + item["id"]]
    insert[design["fallback_line"]] = ["#### 最後の判断基準"]
    output = []
    for i, line in enumerate(original.splitlines(keepends=True), 1):
        output.extend(x + "\n" for x in insert.get(i, []))
        output.append(line)
    candidate = "".join(output)
    return candidate, report


def bundle():
    design = json.loads(DESIGN.read_bytes())
    rules_raw = RULES.read_bytes()
    sources = pc.read_sources()
    candidate, report = render(design, rules_raw, sources)
    original = sources[TARGET]
    return {
        "schema": "pjt04-policy-structure-bundle-v1",
        "state": "PROPOSED_REVIEW_REQUIRED",
        "scope": "dev_only",
        "candidate_id": CANDIDATE_ID,
        "changed_file": TARGET,
        "source_sha256": {k: hashlib.sha256(v.encode("utf-8")).hexdigest() for k, v in sources.items()},
        "rule_sha256": rules_digest(rules_raw),
        "design_sha256": hashlib.sha256(DESIGN.read_bytes()).hexdigest(),
        "original_prompt_sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
        "candidate_prompt_sha256": hashlib.sha256(candidate.encode("utf-8")).hexdigest(),
        "source_article_count": report["article_count"],
        "warning_groups": len(design["warn_groups"]),
        "safe_conditions": len(design["safe_conditions"]),
        "candidate_prompt": candidate,
        "limits": [
            "All source lines are retained; the added structure may change model behavior.",
            "Review references do not define additional or necessary rule conditions.",
            "No live evaluation, no policy change, no automatic adoption.",
        ],
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    target = args.output.resolve()
    _require(not target.is_relative_to(pc.REPO) or
             target.is_relative_to(pc.REPO / "evals/promptfoo/output"),
             "output must be outside repository or ignored output directory")
    data = bundle()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(json.dumps({k: v for k, v in data.items() if k != "candidate_prompt"},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
