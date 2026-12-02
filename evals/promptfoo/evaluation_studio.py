"""PJT04 Evaluation Studio: 原票を再計算してローカルHTMLを出力する。

開発分割の評価専用。ネットワーク、実行ボタン、投稿本文の表示は持たない。
ハッシュ照合は内容整合性の確認であり、実モデルの来歴を認証しない。
"""
from __future__ import annotations

import argparse
from collections import Counter
from html import escape
import json
import math
from pathlib import Path

from diagnose_pjt04 import diagnose, extract_dev, fixed_dev, compare
from experiment_selection import canonical, digest, items_from, require, select_candidates
from hypothesis_pjt04 import propose_hypotheses
from paired_statistics import paired_statistics, sample_size_plan

REPO = Path(__file__).resolve().parents[2]
CSS = """
:root{font:15px system-ui,sans-serif;color:#183247;background:#eef3f7;color-scheme:light}
*{box-sizing:border-box}body{margin:0}header{background:#163649;color:white;padding:26px max(18px,calc((100vw - 1180px)/2))}
header h1{font-size:30px;margin:0 0 8px}header p{color:#d5e5ef;margin:5px 0}nav{display:flex;flex-wrap:wrap;gap:16px;margin-top:16px}nav a{color:#e8f4fa}
main{max-width:1220px;margin:auto;padding:18px}section{background:white;border:1px solid #d7e2ea;border-radius:10px;padding:22px;margin:18px 0}
h2{font-size:21px;margin:0 0 12px}h3{font-size:16px;margin:18px 0 9px}p{line-height:1.6}.note{color:#516c80}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.cards article{border:1px solid #d7e2ea;background:white;padding:14px;border-radius:8px}
.cards small,.cards span{display:block;color:#516c80;font-size:12px}.cards strong{font-size:25px;display:block;margin:8px 0;color:#173f56;overflow-wrap:anywhere}
.scroll{overflow:auto;margin:12px 0}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:9px;border-bottom:1px solid #e3eaf0;overflow-wrap:anywhere}
th{background:#eaf1f6;color:#35546a}td:first-child{font-weight:600}details{margin-top:14px}summary{cursor:pointer;font-weight:600;color:#2c5770}
.bar-row{display:grid;grid-template-columns:minmax(70px,120px) 1fr 75px;gap:10px;align-items:center;margin:7px 0}
.track{background:#e7edf2;height:11px;border-radius:4px;overflow:hidden}.fill{height:100%;background:#357d9a}
.status{font-weight:600}.warning{border-left:4px solid #ab7928;background:#fbf7ed;padding:12px 14px}
footer{color:#516c80;text-align:center;padding:18px}a:focus,summary:focus{outline:2px solid #2079b4}
@media(max-width:640px){main{padding:10px}section{padding:14px}header h1{font-size:24px}th,td{padding:7px}}
"""


def build_view(source, split_dir, baseline, plan, records, plan_sha):
    """既存の検証関数で再計算する。表示用の事前集計ファイルは受け付けない。"""
    selection = select_candidates(source, split_dir, baseline, plan, records,
                                  expected_plan_sha256=plan_sha)
    all_cases, dev, manifest = fixed_dev(source, split_dir)
    base_report, base_rows = diagnose(dev, extract_dev(all_cases, dev, items_from(baseline)),
                                     plan["model"], plan["region"])
    comparisons = {}
    for cid, raw in sorted(records.items()):
        if selection["rows"][cid]["status"] == "INVALID":
            continue
        report, rows = diagnose(dev, items_from(raw), plan["model"], plan["region"])
        comparisons[cid] = {"diagnostic": report, "paired": compare(base_rows, rows),
                            "statistics": paired_statistics(base_rows, rows)}
    return {
        "scope": "dev_only", "evidence_kind": plan["evidence_kind"],
        "model": plan["model"], "region": plan["region"],
        "dataset_rows": len(all_cases), "dev_rows": len(dev),
        "split_counts": {k: {"rows": v["rows"], "groups": v["groups"]}
                         for k, v in manifest["splits"].items()},
        "baseline": base_report, "hypotheses": propose_hypotheses(base_rows),
        "selection": selection, "comparisons": comparisons,
        "sample_plan": sample_size_plan(),
        "hashes": {"dataset": digest(source), "dev": manifest["splits"]["dev"]["sha256"],
                   "plan": plan_sha, "baseline": digest(baseline),
                   **{"candidate:" + k: digest(v) for k, v in sorted(records.items())}},
        "limits": [
            "開発分割のみ。校正・検証の予測結果は表示しない。",
            "実行来歴は独立認証していない。観測値は最終採用・本番安全性・非劣性の証明ではない。",
            "費用は原票の推定値。請求額や独立確認済み価格ではない。",
            "プロンプト・コードの実行条件照合は固定実験の別工程で確認する。",
            "投稿本文・判定理由・ケースIDはHTMLへ転記しない。",
        ],
    }


def e(value):
    return escape("—" if value is None else str(value), quote=True)


def pct(value):
    return "—" if value is None else f"{value * 100:.1f}%"


def delta(value):
    return "—" if value is None else f"{value * 100:+.2f} pt"


def num(value, digits=4):
    return "—" if value is None else f"{value:.{digits}f}" if isinstance(value, float) else str(value)


def table(headers, rows):
    return ("<div class='scroll'><table><thead><tr>"
            + "".join("<th scope='col'>" + e(h) + "</th>" for h in headers)
            + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join("<td>" + e(v) + "</td>" for v in row) + "</tr>" for row in rows)
            + "</tbody></table></div>")


def cards(rows):
    return "<div class='cards'>" + "".join(
        "<article><small>" + e(k) + "</small><strong>" + e(v) + "</strong><span>" + e(s) + "</span></article>"
        for k, v, s in rows) + "</div>"


def section(anchor, title, body):
    return "<section id='" + e(anchor) + "'><h2>" + e(title) + "</h2>" + body + "</section>"


def confusion_row(name, m):
    return [name, m["rows"], m["positive"], m["negative"], m["tp"], m["fp"], m["fn"], m["tn"],
            m["unresolved_positive"] + m["unresolved_negative"], pct(m["recall_conservative"]),
            pct(m["precision"]), pct(m["fpr_resolved"]), pct(m["article_recall_all_positive"])]


CONFUSION = ["対象", "件数", "陽性", "陰性", "TP", "FP", "FN", "TN", "未解決",
             "保守的Recall", "Precision", "FPR (解決済み)", "条文正解/全陽性"]


def recall_bars(languages):
    parts = []
    for lang, m in languages.items():
        v = m["recall_conservative"]
        width = 0 if v is None else min(100, max(0, 100 * v))
        parts.append("<div class='bar-row'><span>" + e(lang) + "</span><div class='track'>"
                     + f"<div class='fill' style='width:{width:.6f}%'></div></div>"
                     + "<span>" + e(pct(v)) + "</span></div>")
    return "".join(parts)


def effect_rows(cid, stats):
    result = []
    for lang, record in [("全体", stats["overall"])] + list(stats["language"].items()):
        for name, value in record.items():
            interval = value["exploratory_interval_95"]
            interval_text = "—" if interval is None else delta(interval[0]) + " ～ " + delta(interval[1])
            result.append([cid, lang, name, value["cases"], value["scenario_groups"],
                           delta(value["delta"]), interval_text, value["status"]])
    return result


def html_for(v):
    s, b = v["selection"], v["baseline"]
    m = b["overall"]
    synthetic = v["evidence_kind"] == "synthetic"
    label = "合成デモ・実モデル未測定" if synthetic else "申告ライブ原票・実行来歴未認証"
    cost_label = "仮想費用 USD" if synthetic else "原票推定費用 USD"
    latency_label = "仮想 p95 秒" if synthetic else "原票判定 p95 秒"
    parts = [cards([
        ("開発評価", v["dev_rows"], f"全配布/入力 {v['dataset_rows']} 件中"),
        ("基準 Recall", pct(m["recall_conservative"]), "未解決陽性を分母に含む"),
        ("基準 Precision", pct(m["precision"]), "判定済み警告の適合率"),
        ("基準 FN / FP", f"{m['fn']} / {m['fp']}", "確定見逃し / 誤検知"),
        ("選定状態", s["status"], "本採用なし"),
    ])]
    coverage = table(["分割", "件数", "シナリオ数"],
                     [[k, x["rows"], x["groups"]] for k, x in v["split_counts"].items()])
    body = "<p class='note'>基準方式の全件結果から固定devだけを抽出し再計算。</p>" + coverage
    body += table(CONFUSION, [confusion_row("全体", m)])
    body += "<h3>言語別 保守的Recall</h3>" + recall_bars(b["language"])
    body += table(CONFUSION, [confusion_row(k, x) for k, x in b["language"].items()])
    body += "<h3>対訳シナリオ</h3>" + table(["項目", "群数"], b["translation_groups"].items())
    parts.append(section("baseline", "01 基準性能・データ範囲", body))

    body = "<p class='note'>原因候補の分類。実際の原因を確定するものではない。</p>"
    body += table(CONFUSION, [confusion_row(k, x) for k, x in b["expected_rule"].items()])
    for tag, values in b["tags"].items():
        body += "<details><summary>" + e(tag) + " 別の内訳</summary>"
        body += table(CONFUSION, [confusion_row(k, x) for k, x in values.items()]) + "</details>"
    ct = Counter(r["issue"] for r in b["review_queue"])
    body += "<h3>レビュー対象の件数</h3>" + table(["種類", "件数"], sorted(ct.items()))
    parts.append(section("diagnostics", "02 誤判定・規約別診断", body))

    body = "<p>候補族に登録された仮説のみ。変更案と根拠件数を示す。</p>"
    body += table(["仮説ID", "優先度", "根拠件数", "元投稿群", "単一変更案", "評価指標"],
                  [[h["hypothesis_id"], h["priority"], h["observed_evidence"]["cases"],
                    h["observed_evidence"]["scenario_groups"], h["single_change"], h["primary_metric"]]
                   for h in v["hypotheses"]["candidates"]])
    parts.append(section("hypotheses", "03 改善仮説", body))

    body = "<p class='warning'>全体・言語別FN非増加、原票完全性、費用と時間の既知値で候補を評価。"
    body += "HOLD/INVALIDの候補があれば選定は未確定。非支配集合は既知の実行可能候補に限定。</p>"
    body += table(["方式", "状態", "F1", "FN", "FP", "最弱言語Recall", cost_label, latency_label, "理由"],
                  [[cid, r["status"], pct(r.get("f1")), (r.get("measurement") or {}).get("fn"),
                    (r.get("measurement") or {}).get("fp"), pct((r.get("objectives") or {}).get("worst_language_recall")),
                    num((r.get("objectives") or {}).get("estimated_cost_usd")),
                    num((r.get("objectives") or {}).get("p95_sec"), 3), " / ".join(r["reasons"])]
                   for cid, r in s["rows"].items()])
    body += "<p>既知の非支配集合: " + e(", ".join(s["observed_frontier"]) or "なし")
    body += " / F1のみの最高候補: " + e(", ".join(s["f1_only_best"]) or "なし") + "</p>"
    body += "<p>状態: " + e(s["status"]) + " / 本採用判断: 未実施</p>"
    parts.append(section("selection", "04 制約付きPareto候補選定", body))

    body = "<p class='note'>候補−基準の差。Recallは増加、FPRは減少が望ましい。区間は開発上の探索的95%区間。</p>"
    if not v["comparisons"]:
        body += "<p>照合済み比較候補なし。</p>"
    for cid, c in v["comparisons"].items():
        p = c["paired"]["overall"]
        body += "<h3>" + e(cid) + "</h3>"
        body += table(["回復FN", "新規FN", "解消FP", "新規FP", "未解決ペア"],
                      [[p[k] for k in ("recovered_fn", "new_fn", "corrected_fp", "new_fp", "unresolved_pairs")]])
        body += table(CONFUSION, [confusion_row(k, x) for k, x in c["diagnostic"]["language"].items()])
        rows = effect_rows(cid, c["statistics"])
        headers = ["候補", "言語", "指標", "件数", "群数", "差", "探索的95%区間", "状態"]
        body += table(headers, rows[:2])
        body += "<details><summary>言語別の統計比較</summary>" + table(headers, rows[2:]) + "</details>"
    parts.append(section("statistics", "05 対応比較・統計評価", body))

    body = "<p>0見逃し・独立代表陽性群・固定候補族を仮定した必要標本数。実際の安全性の証明ではない。</p>"
    body += table(["許容リスク", "候補数", "必要陽性群"],
                  [[pct(x["risk_limit"]), x["family_size"], x["positive_groups"]]
                   for x in v["sample_plan"]["minimum_groups"]])
    body += "<h3>入力の内容ハッシュ</h3>" + table(["識別子", "SHA-256"], v["hashes"].items())
    body += "<ul>" + "".join("<li>" + e(x) + "</li>" for x in v["limits"]) + "</ul>"
    parts.append(section("provenance", "06 再現性・評価限界", body))
    nav = [("baseline", "基準性能"), ("diagnostics", "誤判定"), ("hypotheses", "改善仮説"),
           ("selection", "候補選定"), ("statistics", "統計評価"), ("provenance", "再現性")]
    return ("<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
            "<title>PJT04 Evaluation Studio</title><style>" + CSS + "</style></head><body>"
            "<header><h1>PJT04 Evaluation Studio</h1><p>" + e(label)
            + " | 開発分割限定 | ローカル読取専用</p><p>Model: " + e(v["model"])
            + " / Region: " + e(v["region"]) + "</p><nav>"
            + "".join("<a href='#" + e(k) + "'>" + e(t) + "</a>" for k, t in nav)
            + "</nav></header><main>" + "".join(parts)
            + "</main><footer>実行・デプロイ機能なし。最終評価と本採用は別工程。</footer></body></html>")


def render(source, split_dir, baseline, plan, records, plan_sha, output):
    target = Path(output).resolve()
    require(target.suffix.lower() == ".html", "HTML output required")
    ignored = REPO / "evals/promptfoo/output"
    require(not target.is_relative_to(REPO) or target.is_relative_to(ignored),
            "repo output must be under ignored output")
    content = html_for(build_view(source, split_dir, baseline, plan, records, plan_sha))
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("x", encoding="utf-8", newline="\n") as f:
        f.write(content)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--split", type=Path, required=True)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--expected-plan-sha256", required=True)
    parser.add_argument("--candidate", action="append", default=[], metavar="ID=PATH")
    parser.add_argument("--output", type=Path, required=True)
    a = parser.parse_args()
    records = {}
    for item in a.candidate:
        cid, sep, path = item.partition("=")
        require(sep and cid and path and cid not in records, "invalid/duplicate candidate argument")
        records[cid] = Path(path).read_bytes()
    render(a.dataset.read_bytes(), a.split, a.baseline.read_bytes(), json.loads(a.plan.read_bytes()),
           records, a.expected_plan_sha256, a.output)
    print("STUDIO_RENDERED")


if __name__ == "__main__":
    main()
