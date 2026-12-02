"""PJT04: 多言語対訳を独立標本として数えない、開発分割の探索的統計評価。

シナリオを単位に対応付き再標本化する。推論結果と参照が不完全なら
該当する指標はHOLD。開発データ上の区間は独立最終評価・保証ではない。
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
import random

LANGS = frozenset(("ja", "en", "zh", "ar", "fr", "sw"))
POS = frozenset(("tp", "fn", "unresolved_positive"))
NEG = frozenset(("tn", "fp", "unresolved_negative"))


def _prob(value):
    return type(value) in (int, float) and math.isfinite(value) and 0 < value < 1


def minimum_zero_miss_groups(risk_limit, error_probability=0.05, family_size=1):
    """独立代表陽性群・固定候補族で0見逃しの場合の必要群数。

    片側二項検定をBonferroniで補正する条件付きの標本数設計。
    ここでの失敗は「陽性元投稿のいずれかの言語を見逃す」こと。
    """
    if not _prob(risk_limit) or not _prob(error_probability):
        raise ValueError("risk and error probability must be in (0, 1)")
    if type(family_size) is not int or family_size < 1:
        raise ValueError("family_size must be positive integer")
    threshold = math.log(error_probability) - math.log(family_size)
    log_success = math.log1p(-risk_limit)
    n = max(1, math.ceil(threshold / log_success))
    # 浮動小数点境界でも最小の整数を確認する。
    while n > 1 and (n - 1) * log_success <= threshold:
        n -= 1
    while n * log_success > threshold:
        n += 1
    return n


def zero_miss_upper_bound(n, error_probability=0.05, family_size=1):
    """0件の場合の片側上限。実データへの適用は前提の独立確認が必要。"""
    if type(n) is not int or n < 1:
        raise ValueError("positive group count required")
    if not _prob(error_probability) or type(family_size) is not int or family_size < 1:
        raise ValueError("invalid confidence or family size")
    return -math.expm1((math.log(error_probability) - math.log(family_size)) / n)


def sample_size_plan():
    return {
        "unit": "independent representative positive original-post group",
        "risk": "any evaluated language missed in a positive group",
        "assumption": "fixed candidate family, independent representative groups, zero observed group misses",
        "error_probability": 0.05,
        "minimum_groups": [
            {"risk_limit": risk, "family_size": family,
             "positive_groups": minimum_zero_miss_groups(risk, 0.05, family)}
            for risk in (0.05, 0.01) for family in (1, 5)
        ],
        "scope": "planning illustration, not an official target or a statistical certificate",
    }


def _is_positive(row):
    value = row["outcome"]
    if value in POS:
        return True
    if value in NEG:
        return False
    raise ValueError("unknown prediction outcome")


def _paired_groups(baseline, candidate):
    b = {r["id"]: r for r in baseline}
    c = {r["id"]: r for r in candidate}
    if not b or b.keys() != c.keys() or len(b) != len(baseline) or len(c) != len(candidate):
        raise ValueError("paired case set mismatch")
    groups = defaultdict(list)
    for pid in sorted(b):
        x, y = b[pid], c[pid]
        keys = ("scenario_id", "language", "language_bucket", "expected_rule")
        if any(x[k] != y[k] for k in keys) or _is_positive(x) != _is_positive(y):
            raise ValueError("paired reference mismatch")
        groups[x["scenario_id"]].append((x, y))
    output = []
    for gid, rows in sorted(groups.items()):
        languages = [x["language"] for x, _ in rows]
        positive = _is_positive(rows[0][0])
        rules = {x["expected_rule"] for x, _ in rows}
        if len(rules) != 1 or any(_is_positive(x) != positive for x, _ in rows):
            raise ValueError("inconsistent scenario reference")
        if len(rows) == 6 and set(languages) == LANGS:
            shape = "parallel"
        elif len(rows) == 1:
            parts = languages[0].split("+")
            if len(parts) < 2 or len(parts) != len(set(parts)) or not set(parts) <= LANGS:
                raise ValueError("invalid mixed-language scenario")
            shape = "mixed"
        else:
            raise ValueError("incomplete or duplicate translation scenario")
        for x, _ in rows:
            bucket = x["language"] if shape == "parallel" else "mixed"
            if x["language_bucket"] != bucket:
                raise ValueError("language bucket mismatch")
        output.append((gid, positive, shape, rows))
    return output


def _percentile(values, q):
    ordered = sorted(values)
    i = (len(ordered) - 1) * q
    lo, hi = math.floor(i), math.ceil(i)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (i - lo)


def _effect(groups, positive, language, repetitions, seed):
    """対応した群をラベルと対訳/混在の層内で再標本化する。"""
    strata = defaultdict(list)
    unresolved = 0
    metric = "tp" if positive else "fp"
    for _, label, shape, pairs in groups:
        if label != positive:
            continue
        pairs = [(x, y) for x, y in pairs
                 if language is None or x["language_bucket"] == language]
        if not pairs:
            continue
        unresolved += sum(x["outcome"].startswith("unresolved") or
                          y["outcome"].startswith("unresolved") for x, y in pairs)
        strata[shape].append((len(pairs), sum(x["outcome"] == metric for x, _ in pairs),
                             sum(y["outcome"] == metric for _, y in pairs)))

    cells = [row for _, rows in sorted(strata.items()) for row in rows]
    n = sum(a for a, _, _ in cells)
    report = {
        "cases": n, "scenario_groups": len(cells), "unresolved_pairs": unresolved,
        "strata_groups": {k: len(v) for k, v in sorted(strata.items())},
        "baseline_rate": None, "candidate_rate": None, "delta": None,
        "exploratory_interval_95": None,
    }
    if not n:
        return {**report, "status": "NOT_APPLICABLE"}
    if unresolved:
        return {**report, "status": "HOLD_UNRESOLVED"}
    b = sum(a for _, a, _ in cells)
    c = sum(a for _, _, a in cells)
    report.update(baseline_rate=b / n, candidate_rate=c / n, delta=(c - b) / n)
    if len(cells) < 2:
        return {**report, "status": "INSUFFICIENT_GROUPS"}

    rng = random.Random(seed)
    draws = []
    for _ in range(repetitions):
        total, diff = 0, 0
        for _, rows in sorted(strata.items()):
            for _ in rows:
                count, base, cand = rows[rng.randrange(len(rows))]
                total += count
                diff += cand - base
        draws.append(diff / total)
    lo, hi = _percentile(draws, 0.025), _percentile(draws, 0.975)
    # 変動のない観測から確実な改善/安全性を主張しない。
    if lo == hi:
        return {**report, "status": "DEGENERATE_INTERVAL"}
    return {**report, "status": "EXPLORATORY_ESTIMATE",
            "exploratory_interval_95": [lo, hi]}


def _group_risk(groups):
    positive = [rows for _, label, _, rows in groups if label]
    ct = Counter()
    for rows in positive:
        if any(x["outcome"].startswith("unresolved") or y["outcome"].startswith("unresolved")
               for x, y in rows):
            ct["unresolved"] += 1
            continue
        base = any(x["outcome"] == "fn" for x, _ in rows)
        cand = any(y["outcome"] == "fn" for _, y in rows)
        ct["baseline_missed"] += base
        ct["candidate_missed"] += cand
        ct["newly_missed"] += not base and cand
        ct["recovered"] += base and not cand
    return {
        "positive_groups": len(positive),
        "complete_groups": len(positive) - ct["unresolved"],
        "unresolved_groups": ct["unresolved"],
        "baseline_missed_groups_complete_pairs": ct["baseline_missed"],
        "candidate_missed_groups_complete_pairs": ct["candidate_missed"],
        "newly_missed_groups": ct["newly_missed"],
        "recovered_groups": ct["recovered"],
        "scope": "counts on complete pairs only; unresolved groups are not safe",
    }


def paired_statistics(baseline_rows, candidate_rows, *, repetitions=2000, seed=20261202):
    if type(repetitions) is not int or not 200 <= repetitions <= 20000 or type(seed) is not int:
        raise ValueError("invalid bootstrap configuration")
    groups = _paired_groups(baseline_rows, candidate_rows)

    def effects(language):
        return {
            "recall": _effect(groups, True, language, repetitions, seed),
            "false_positive_rate": _effect(groups, False, language, repetitions, seed),
        }

    buckets = sorted({x["language_bucket"] for _, _, _, rows in groups for x, _ in rows})
    return {
        "schema": "pjt04-paired-statistics-v1",
        "scope": "development-only exploratory paired scenario bootstrap",
        "method": "percentile bootstrap stratified by reference label and scenario shape",
        "delta_direction": "candidate minus baseline; higher recall and lower FPR are desirable",
        "repetitions": repetitions, "seed": seed,
        "overall": effects(None),
        "language": {lang: effects(lang) for lang in buckets},
        "positive_group_risk": _group_risk(groups),
        "sample_size_planning": sample_size_plan(),
        "limitations": [
            "Translations are not independent observations; group-level resampling preserves their dependence.",
            "Intervals describe variation in this selected development set; no confirmatory inference.",
            "Small or singleton strata, selection, semantic overlap and degenerate bootstrap limit interpretation.",
            "Unresolved predictions block rates for the affected metric; cost and production safety are separate.",
            "Per-language intervals are not adjusted for simultaneous comparisons.",
            "Sample-size calculations require independently sampled representative groups and a fixed candidate family.",
        ],
    }
