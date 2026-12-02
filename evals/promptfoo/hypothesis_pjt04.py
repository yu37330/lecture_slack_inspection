"""開発用誤判定から検証可能な改善仮説を列挙する。原因の確定・自動採用はしない。"""
from collections import Counter, defaultdict

LANGS = frozenset(("ja", "en", "zh", "ar", "fr", "sw"))
OUTCOMES = frozenset(("tp", "tn", "fp", "fn", "unresolved_positive", "unresolved_negative"))


def _support(rows, selected):
    return {"cases": len(selected), "scenario_groups": len({r["scenario_id"] for r in selected}),
            "eligible_cases": len(rows), "eligible_groups": len({r["scenario_id"] for r in rows})}


def _ranked_buckets(rows, key, predicate, limit=3):
    by_key = defaultdict(list)
    for row in rows:
        by_key[row[key]].append(row)
    buckets = []
    for name, group in sorted(by_key.items()):
        errors = [r for r in group if predicate(r)]
        if errors:
            buckets.append({"slice": name, **_support(group, errors)})
    return sorted(buckets, key=lambda b: (-b["scenario_groups"], -b["cases"], b["slice"]))[:limit]


def propose_hypotheses(rows):
    """diagnose()の照合済みdev行のみを渡す。LLM/APIを呼ばない。"""
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("nonempty unique development rows required")
    if any(r["outcome"] not in OUTCOMES for r in rows):
        raise ValueError("unknown diagnostic outcome")
    pos = [r for r in rows if r["outcome"] in ("tp", "fn", "unresolved_positive")]
    neg = [r for r in rows if r["outcome"] in ("tn", "fp", "unresolved_negative")]
    failures = [r for r in rows if r["outcome"].startswith("unresolved")]
    fn = [r for r in pos if r["outcome"] == "fn"]
    fp = [r for r in neg if r["outcome"] == "fp"]
    tp = [r for r in pos if r["outcome"] == "tp"]
    wrong_article = [r for r in tp if r["article_correct"] is False]
    candidates = []

    def add(key, priority, hypothesis, intervention, evidence, slices, metric):
        candidates.append({
            "hypothesis_id": key, "priority": priority, "status": "PROPOSED_NOT_TESTED",
            "hypothesis": hypothesis, "single_change": intervention,
            "observed_evidence": evidence, "diagnostic_slices": slices,
            "primary_metric": metric,
            "comparison": "same fixed dev cases and same inference settings except the single change",
            "guardrails": ["overall and per-language observed FN nonincrease",
                           "no unresolved prediction or receipt mismatch",
                           "measure FP, article correctness, cost and latency separately"],
        })

    if failures:
        add("H01_OUTPUT_RELIABILITY", 0,
            "判定不能が出力契約・実行経路の問題に由来する可能性",
            "失敗原票を調べ、原因別に出力検証または再試行の一要因だけを変更する",
            _support(rows, failures), _ranked_buckets(rows, "language_bucket",
                lambda r: r["outcome"].startswith("unresolved")), "unresolved count")
    if fn:
        add("H02_RULE_COVERAGE", 1,
            "特定条文の意味や適用条件が判定指示から十分に伝わっていない可能性",
            "見逃し集中条文の判定条件を一つだけ明確化する",
            _support(pos, fn), _ranked_buckets(pos, "expected_rule",
                lambda r: r["outcome"] == "fn"), "FN count")
    groups = defaultdict(list)
    for row in pos:
        groups[row["scenario_id"]].append(row)
    discrepant = [group for group in groups.values()
                  if len(group) == 6 and {r["language"] for r in group} == LANGS
                  and {r["outcome"] for r in group} == {"tp", "fn"}]
    if discrepant:
        eligible = [r for group in groups.values() if len(group) == 6
                    and {r["language"] for r in group} == LANGS
                    and all(r["outcome"] in ("tp", "fn") for r in group) for r in group]
        affected = [r for group in discrepant for r in group if r["outcome"] == "fn"]
        add("H03_MULTILINGUAL", 2,
            "同じ陽性シナリオでも言語によって判定条件の理解が異なる可能性",
            "対訳の意味を確認後、言語非依存の判定指示を一つ追加する",
            {**_support(eligible, affected), "disagreeing_positive_parallel_groups": len(discrepant)},
            _ranked_buckets(eligible, "language_bucket", lambda r: r in affected),
            "FN by language and positive-group disagreement")
    if fp:
        add("H04_SAFE_BOUNDARIES", 3,
            "正常投稿と違反投稿の境界が不明瞭な可能性",
            "誤検知の集中する開発カテゴリから正負の対比例を一組追加する",
            _support(neg, fp), _ranked_buckets(neg, "category",
                lambda r: r["outcome"] == "fp"), "FP count")
    if wrong_article:
        add("H05_ARTICLE_SELECTION", 4,
            "二値判定成功後の条文選択に曖昧さがある可能性",
            "混同条文の選択基準を一つ明確化する",
            _support(tp, wrong_article), _ranked_buckets(tp, "expected_rule",
                lambda r: r["article_correct"] is False), "article accuracy among TP and all positives")
    return {
        "scope": "dev_only",
        "method": "deterministic diagnostic-to-hypothesis rules",
        "prediction_complete": not failures,
        "status": "PROPOSALS" if candidates else "NO_TRIGGERED_HYPOTHESIS",
        "candidates": candidates,
        "limitations": ["Observed patterns are not established causes.",
                        "Small slices and correlated translations limit interpretation.",
                        "Priority is a design choice; no effect or automatic acceptance is claimed.",
                        "Validate translation and reference labels before modifying rules."],
    }
