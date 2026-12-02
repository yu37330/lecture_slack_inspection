"""PJT04: 対訳シナリオを分離しない、性能を参照しない評価データ分割。

公式354件は変更しない。開発・校正・検証用の派生データはGit管理外に出す。
分割は固定seedとラベル・対訳/混在の区分だけで決定する。
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import unicodedata

import yaml

LANGS = frozenset(("ja", "en", "zh", "ar", "fr", "sw"))
SPLITS = ("dev", "calibration", "test")
DEFAULT_SEED = "pjt04-v1-20261202"


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def normalized(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def allocation(n: int) -> list[int]:
    """60/20/20に近い整数配分。3群以上なら各splitの支持数を確保。"""
    counts = [n * w // 5 for w in (3, 1, 1)]
    remainder = n - sum(counts)
    order = sorted(range(3), key=lambda i: (-(n * (3, 1, 1)[i] % 5), i))
    for i in order[:remainder]:
        counts[i] += 1
    if n >= 3:
        for i in range(3):
            if counts[i] == 0:
                j = max(range(3), key=lambda j: counts[j])
                counts[j] -= 1
                counts[i] += 1
    return counts


def grouped_split(cases: list[dict], seed: str = DEFAULT_SEED) -> dict[str, list[dict]]:
    if not isinstance(cases, list) or not cases or not seed:
        raise ValueError("nonempty cases and seed required")
    groups = defaultdict(list)
    ids = set()
    texts = {}
    for case in cases:
        v = case["vars"]
        for key in ("id", "scenario_id", "language", "text"):
            if not isinstance(v.get(key), str) or not v[key].strip():
                raise ValueError("invalid case identity or text")
        if type(v.get("expected_is_violation")) is not bool:
            raise ValueError("non-boolean expected label")
        article = v.get("expected_article")
        if not isinstance(article, str) or bool(article.strip()) != v["expected_is_violation"]:
            raise ValueError("article and label mismatch")
        if v["id"] in ids:
            raise ValueError("duplicate case id")
        ids.add(v["id"])
        gid = v["scenario_id"]
        key = (v["language"], normalized(v["text"]))
        # 同文が別グループにある場合は分割せず、原票を修正せずに点検へ回す。
        if key in texts and texts[key] != gid:
            raise ValueError("cross-group normalized text overlap; review required")
        texts[key] = gid
        groups[gid].append(v)

    strata = defaultdict(list)
    for gid, rows in groups.items():
        languages = [v["language"] for v in rows]
        labels = {v["expected_is_violation"] for v in rows}
        articles = {v["expected_article"] for v in rows}
        if len(labels) != 1 or len(articles) != 1:
            raise ValueError("translation label or article conflict")
        if len(rows) == len(LANGS) and set(languages) == LANGS:
            shape = "parallel"
        elif len(rows) == 1:
            parts = languages[0].split("+")
            if len(parts) < 2 or len(parts) != len(set(parts)) or not set(parts) <= LANGS:
                raise ValueError("unexpected single-language group")
            shape = "mixed"
        else:
            raise ValueError("incomplete or duplicate translation group")
        strata[(shape, next(iter(labels)))].append(gid)

    assigned = {}
    for key, gids in sorted(strata.items()):
        # hashで順序を固定するため、CSVとJSONLの行順に依存しない。
        ranked = sorted(gids, key=lambda gid: (digest(
            json.dumps([seed, gid], ensure_ascii=False).encode("utf-8")), gid))
        offset = 0
        for name, n in zip(SPLITS, allocation(len(ranked))):
            for gid in ranked[offset:offset + n]:
                assigned[gid] = name
            offset += n

    return {name: sorted((case for case in cases
                          if assigned[case["vars"]["scenario_id"]] == name),
                         key=lambda case: case["vars"]["id"]) for name in SPLITS}


def summary(cases):
    groups = defaultdict(list)
    langs = defaultdict(Counter)
    for case in cases:
        v = case["vars"]
        groups[v["scenario_id"]].append(v)
        lang = v["language"] if v["language"] in LANGS else "mixed"
        langs[lang]["positive" if v["expected_is_violation"] else "negative"] += 1
    return {
        "rows": len(cases), "groups": len(groups),
        "parallel_groups": sum(len(rows) == 6 for rows in groups.values()),
        "mixed_groups": sum(len(rows) == 1 for rows in groups.values()),
        "positive": sum(c["vars"]["expected_is_violation"] for c in cases),
        "negative": sum(not c["vars"]["expected_is_violation"] for c in cases),
        "languages": {lang: {"positive": ct["positive"], "negative": ct["negative"]}
                      for lang, ct in sorted(langs.items())},
    }


def make_outputs(raw: bytes, seed: str):
    cases = yaml.safe_load(raw)
    parts = grouped_split(cases, seed)
    files = {name + ".yaml": yaml.safe_dump(rows, allow_unicode=True,
                                            sort_keys=False).encode("utf-8")
             for name, rows in parts.items()}
    manifest = {
        "schema": "pjt04-grouped-split-v1", "seed": seed, "source_sha256": digest(raw),
        "source": summary(cases),
        "splits": {name: {**summary(parts[name]), "sha256": digest(files[name + ".yaml"])}
                   for name in SPLITS},
        "limitations": [
            "No predictions consumed. Scenario grouping does not establish semantic independence.",
            "Mixed cases are stratified by binary label, not by individual language combinations.",
            "Near-duplicates and translation equivalence require review.",
            "Official full-set evaluation is separate; test labels/results must not be used for tuning.",
            "The supplied dataset was already inspected; a separate new independent set is needed.",
        ],
    }
    files["manifest.json"] = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return files, manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seed", default=DEFAULT_SEED)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    files, manifest = make_outputs(args.dataset.read_bytes(), args.seed)
    if args.verify:
        if not all((args.output / name).read_bytes() == raw for name, raw in files.items()):
            raise ValueError("split files or manifest differ from recomputed version")
    else:
        # 既存の分割を暗黙に上書きしない。
        args.output.mkdir(parents=True, exist_ok=False)
        for name, raw in files.items():
            (args.output / name).write_bytes(raw)
    print(json.dumps(manifest, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
