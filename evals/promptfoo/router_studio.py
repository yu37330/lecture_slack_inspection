"""評価StudioのRouter専用ページ。開発画面と固定test結果を混在させない。

保存済み原票と固定plan/policyから再計算する。実行機能や投稿本文の表示はない。
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from adaptive_router_pjt04 import ROLES, evaluate_frozen
from evaluation_studio import CSS, cards, e, num, pct, section, table, effect_rows
from experiment_selection import require

REPO = Path(__file__).resolve().parents[2]
LABELS = {"micro_only": "Micro単独", "lite_only": "Lite単独",
          "learned": "学習型Router", "fixed_same_routes": "固定ルール"}


def build_view(source, split_dir, plan, plan_lock, policy, policy_lock, dev, calibration, test):
    report = evaluate_frozen(source, split_dir, plan, plan_lock, policy, policy_lock,
                             dev, calibration, test)
    return {
        "report": report, "model": plan["identities"], "budget": plan["max_route_rate"],
        "training_status": policy["training_status"], "dev_cases": policy["dev_cases"],
        "dev_rescue_cases": policy["dev_rescue_cases"], "trials": policy["calibration_trials"],
        "input_sha256": policy["input_sha256"],
    }


def html_for(v):
    r = v["report"]
    m = r["methods"]
    a = m["learned"]
    synthetic = r["evidence_kind"] == "synthetic"
    label = "合成デモ・実モデル未測定" if synthetic else "申告ライブ原票・実行来歴未認証"
    cost_label = "仮想費用 USD" if synthetic else "再生推定費用 USD"
    time_label = "仮想逐次p95 秒" if synthetic else "再生推定逐次p95 秒"
    body = [cards([
        ("検証用投稿", r["test_cases"], "固定test分割のみ"),
        ("Lite追加判定", pct(a["route_rate"]), f"{a['lite_posts']} 件 / 上限 {pct(v['budget'])}"),
        ("Micro非悪化", r["observed_micro_gate"], "観測FN制約と追加率"),
        ("Lite置換品質", r["observed_lite_quality_gate"], "言語別FN・全体FP"),
        ("Lite比費用差", pct(r["replayed_cost_saving_vs_lite"]), "再生推定の削減率"),
    ])]
    comp = "<p class='warning'>固定後testの結果。改善探索や閾値の再選定に使用しない。実cascadeの測定ではない。</p>"
    comp += table(["方式","TP","FP","FN","TN","Recall","Precision","Micro投稿","Lite投稿","API呼出し",
                   cost_label,time_label,"Micro比FN","Lite比FN"],
        [[LABELS[k], x["metrics"]["tp"], x["metrics"]["fp"], x["metrics"]["fn"], x["metrics"]["tn"],
          pct(x["metrics"]["recall_conservative"]), pct(x["metrics"]["precision"]), x["micro_posts"],
          x["lite_posts"], x["replayed_api_calls"], num(x["replayed_estimated_cost_usd"],6),
          num(x["replayed_serial_p95_sec"],3), x["vs_micro"]["overall_fn_delta"],
          x["vs_lite"]["overall_fn_delta"]] for k,x in m.items()])
    rand = r["random_same_routes"]
    comp += table(["ランダム比較","反復数","追加Lite投稿/回","平均FN","平均FP","Micro品質合格回数"],
                  [["同追加数", rand["repeats"],rand["lite_posts_each"],num(rand["mean_fn"],2),
                    num(rand["mean_fp"],2),rand["micro_quality_passes"]]])
    comp += "<p>学習型と固定ルールの経路: " + e("一致" if r["same_routes_as_fixed"] else "不一致") + "。本採用判断なし。</p>"
    body.append(section("methods","01 方式別比較",comp))
    lang_rows = [[LABELS[k], lang, x["positive"], x["negative"], x["fn"], x["fp"],
                  pct(x["recall_conservative"]), pct(x["precision"])]
                 for k, method in m.items() for lang, x in method["language"].items()]
    body.append(section("languages","02 言語別の比較",table(
        ["方式","言語","陽性","陰性","FN","FP","Recall","Precision"],lang_rows)))
    cal = "<p>開発データで学習し、校正データで閾値を選択。"
    cal += " 学習状態: " + e(v["training_status"]) + " / 救済例: " + e(v["dev_rescue_cases"])
    cal += " / 開発投稿: " + e(v["dev_cases"]) + " / 固定閾値: " + e(r["threshold"]) + "</p>"
    cal += table(["閾値","追加Lite投稿","追加率","FN","FP","品質","予算"],
                 [[x["threshold"],x["lite_posts"],pct(x["route_rate"]),x["fn"],x["fp"],
                   x["quality"],x["budget"]] for x in v["trials"]])
    body.append(section("calibration","03 校正時の閾値比較",cal))
    stats = "<p>固定testに対する探索的な対応付きシナリオ区間。非劣性・実運用保証ではない。</p>"
    for name, value in r["paired_intervals"].items():
        rows = effect_rows(name,value)
        headers = ["比較","言語","指標","件数","群数","差","探索的95%区間","状態"]
        stats += table(headers,rows[:2])
        stats += "<details><summary>言語別の区間</summary>" + table(headers,rows[2:]) + "</details>"
    body.append(section("statistics","04 対応統計評価",stats))
    hashes = [("plan",r["plan_sha256"]),("policy",r["policy_sha256"])]
    hashes.extend(("test:"+k,x) for k,x in r["test_sha256"].items())
    for split, vals in v["input_sha256"].items():
        hashes.extend((split+":"+k,x) for k,x in vals.items())
    limits = table(["識別子","SHA-256"],hashes)
    limits += "<ul>"+"".join("<li>"+e(x)+"</li>" for x in r["limitations"])+"</ul>"
    body.append(section("provenance","05 再現性・限界",limits))
    nav = [("methods","方式比較"),("languages","言語別"),("calibration","校正"),
           ("statistics","統計"),("provenance","再現性")]
    return ("<!doctype html><html lang='ja'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'\">"
            "<title>PJT04 Evaluation Studio | Router</title><style>"+CSS+"</style></head><body>"
            "<header><h1>Evaluation Studio | Adaptive Router</h1><p>"+e(label)
            +" | 固定test専用・ローカル読取専用</p><p>Micro: "+e(v["model"]["micro"]["model"])
            +" / Lite: "+e(v["model"]["lite"]["model"])+"</p><nav>"
            +"".join("<a href='#"+e(k)+"'>"+e(t)+"</a>" for k,t in nav)
            +"</nav></header><main>"+"".join(body)
            +"</main><footer>実行・デプロイ機能なし。最終結果を探索へ戻さない。</footer></body></html>")


def render(source, split_dir, plan, plan_lock, policy, policy_lock, dev, calibration, test, output):
    target = Path(output).resolve()
    require(target.suffix.lower() == ".html", "HTML output required")
    require(not target.is_relative_to(REPO) or target.is_relative_to(REPO/"evals/promptfoo/output"),
            "repo output must be under ignored output")
    content = html_for(build_view(source,split_dir,plan,plan_lock,policy,policy_lock,dev,calibration,test))
    target.parent.mkdir(parents=True,exist_ok=True)
    with target.open("x",encoding="utf-8",newline="\n") as f:
        f.write(content)
    return target


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("dataset","split","plan","policy","output"):
        p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--plan-sha256",required=True)
    p.add_argument("--policy-sha256",required=True)
    for split in ("dev","calibration","test"):
        for role in ROLES:
            p.add_argument("--"+split+"-"+role,type=Path,required=True)
    a = p.parse_args()
    records = lambda split: {role:getattr(a,split+"_"+role).read_bytes() for role in ROLES}
    render(a.dataset.read_bytes(),a.split,json.loads(a.plan.read_bytes()),a.plan_sha256,
           json.loads(a.policy.read_bytes()),a.policy_sha256,records("dev"),
           records("calibration"),records("test"),a.output)
    print("ROUTER_STUDIO_RENDERED")


if __name__ == "__main__":
    main()
