"""運営方針・条文ガイド・条文マスタの版と参照関係を検査する（推論なし）。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re

REPO = Path(__file__).resolve().parents[2]
PROMPTS = REPO / "lambda/app_inspect/services/data/prompts"
POLICY_FILES = ("judge_decision.txt", "article_guide.txt")
LANGUAGES = frozenset(("ja", "en", "zh", "ar", "fr", "sw"))
SCHEMA = "pjt04-policy-boundary-v1"
_ID = re.compile(r"(?<![A-Za-z0-9-])[a-z0-9]+(?:-[a-z0-9]+)+(?![A-Za-z0-9-])")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def blob_sha(text):
    # GitのLF版を固定し、WindowsのCRLFによる差は除く。
    raw = text.replace("\r\n", "\n").encode("utf-8")
    return hashlib.sha1(f"blob {len(raw)}\0".encode("ascii") + raw).hexdigest()


def read_sources():
    return {name: (PROMPTS / name).read_text(encoding="utf-8") for name in POLICY_FILES}


def inspect_sources(rules_raw, sources):
    require(set(sources) == set(POLICY_FILES), "policy source set mismatch")
    articles = json.loads(rules_raw)["articles"]
    ids = [a["id"] for a in articles]
    require(all(isinstance(x, str) and x for x in ids) and len(ids) == len(set(ids)),
            "invalid article IDs")
    decision = sources["judge_decision.txt"].splitlines()
    guide = sources["article_guide.txt"].splitlines()
    # 規約本文・運営方針・投稿の境界を明示。本文の意味は自動推定しない。
    markers = ("### 警告する (warn)", "### 警告しない (safe)", "## 投稿内容")
    require(all(decision.count(m) == 1 for m in markers), "policy section missing")
    warn, safe, post = (decision.index(m) for m in markers)
    require(warn < safe < post, "policy section order mismatch")
    warn_lines = {i + 1 for i in range(warn + 1, safe)
                  if decision[i].strip().startswith(("-", "1.", "2.", "3.", "4."))}
    safe_lines = {i + 1 for i in range(safe + 1, post)
                  if decision[i].strip().startswith(("-", "迷う場合:"))}
    guide_refs = {}
    for i, line in enumerate(guide, 1):
        if line.startswith("- "):
            require(line.count("→") == 1, "invalid guide mapping")
            refs = _ID.findall(line.split("→", 1)[1])
            require(bool(refs) and set(refs) <= set(ids), "guide contains unknown article ID")
            guide_refs[i] = refs
    require(bool(warn_lines) and bool(safe_lines) and bool(guide_refs), "empty policy sections")
    mapped = set(x for row in guide_refs.values() for x in row)
    return {
        "article_count": len(ids),
        "guide_mapping_count": len(guide_refs),
        "mapped_article_ids": sorted(mapped),
        "not_explicitly_mapped_article_ids": sorted(set(ids) - mapped),
        "warn_lines": sorted(warn_lines),
        "safe_lines": sorted(safe_lines),
        "guide_refs": guide_refs,
        "policy_blob_sha1": {name: blob_sha(sources[name]) for name in POLICY_FILES},
    }


def validate_design(design, rules_raw, sources):
    """新規対照例の根拠が現行ソースの警告/非警告の範囲にあるかを確認。
    ラベル・翻訳の意味的な妥当性や、判定モデルの精度は証明しない。
    """
    report = inspect_sources(rules_raw, sources)
    require(design.get("schema") == SCHEMA, "unexpected boundary schema")
    require(design.get("policy_blob_sha1") == report["policy_blob_sha1"],
            "policy source version mismatch")
    require(isinstance(design.get("pairs"), list) and design["pairs"], "missing boundary pairs")
    for pair in design["pairs"]:
        require(pair.get("relation") == "flip", "boundary pair must flip")
        for role in ("anchor", "variant"):
            entry = pair[role]
            label = entry.get("label")
            require(type(label) is bool, "invalid boundary label")
            refs = entry.get("policy_lines")
            allowed = report["warn_lines"] if label else report["safe_lines"]
            require(isinstance(refs, list) and bool(refs)
                    and all(type(i) is int and i in allowed for i in refs)
                    and len(refs) == len(set(refs)), "invalid decision source reference")
            if label:
                line = entry.get("guide_line")
                require(type(line) is int and entry.get("article") in report["guide_refs"].get(line, []),
                        "article guide reference mismatch")
            else:
                require(entry.get("guide_line") is None, "safe entry must not claim an article guide line")
    return report
