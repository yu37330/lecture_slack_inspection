"""PJT04: 中断・再開可能な評価用チェックポイント（ローカルSQLite）。

既存のBedrock経路Bを使う。成功したケースを再推論しない。
呼出回数は厳格な上限、トークン/推定費用はケース境界での停止閾値。
日次枠の回復・講座の利用条件を確認した人が明示的に開始する。
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.metadata
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import yaml

REPO = Path(__file__).resolve().parents[2]
SCHEMA = "pjt04-checkpoint-v1"
REGION = "ap-northeast-1"
MODEL = "amazon.nova-lite-v1:0"
MAX_PER_CASE = 2
MAX_OUTPUT_TOKENS = 1024


def require(ok, message):
    if not ok:
        raise ValueError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def nonnegative(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def fingerprint():
    # 実際の入力ファイルと依存版を固定。公開repoに原票を置かない。
    def git(*args):
        return subprocess.check_output(["git", "-C", str(REPO), *args])
    require(not git("status", "--porcelain", "--untracked-files=all"),
            "clean tracked checkout required")
    paths = git("ls-files", "-z", "--", "lambda", "evals/promptfoo").decode("utf-8").split("\0")
    files = {p: sha((REPO / p).read_bytes()) for p in paths if p}
    return {"commit": git("rev-parse", "HEAD").decode().strip(),
            "files_sha256": sha(canonical(files).encode("utf-8")),
            "python": sys.version.split()[0],
            "dependencies": {p: importlib.metadata.version(p) for p in
                             ("boto3", "botocore", "openai", "requests", "PyYAML")}}


def dataset(path, expected_sha=None):
    raw = Path(path).read_bytes()
    digest = sha(raw)
    require(expected_sha is None or digest == expected_sha, "dataset version mismatch")
    cases = yaml.safe_load(raw)
    require(isinstance(cases, list) and bool(cases), "empty dataset")
    seen = set()
    for case in cases:
        v = case["vars"]
        require(isinstance(v.get("id"), str) and bool(v["id"]) and v["id"] not in seen,
                "invalid or duplicate case ID")
        require(isinstance(v.get("text"), str) and bool(v["text"].strip())
                and isinstance(v.get("scenario_id"), str) and isinstance(v.get("language"), str)
                and type(v.get("expected_is_violation")) is bool,
                "invalid case input")
        seen.add(v["id"])
    return cases, digest


def local_path(path):
    path = Path(path).resolve()
    require(not path.is_relative_to(REPO), "checkpoint DB/output must be outside repository")
    return path


@contextmanager
def connection(path):
    path = local_path(path)
    require(path.is_file(), "checkpoint DB does not exist")
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA synchronous=FULL")
        yield db
    finally:
        db.close()


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def init_db(path, plan):
    path = local_path(path)
    require(not path.exists(), "checkpoint DB already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    # O_EXCLで既存原票を上書きしない。
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with connection(path) as db:
        db.executescript("""
          CREATE TABLE plan (body TEXT NOT NULL);
          CREATE TABLE segments (
            id INTEGER PRIMARY KEY, status TEXT NOT NULL, call_cap INTEGER NOT NULL,
            token_threshold INTEGER, usd_threshold REAL, retry_failed INTEGER NOT NULL,
            created TEXT NOT NULL, reason TEXT
          );
          CREATE TABLE attempts (
            id INTEGER PRIMARY KEY, segment INTEGER NOT NULL, case_id TEXT NOT NULL,
            status TEXT NOT NULL, charged_calls INTEGER NOT NULL,
            created TEXT NOT NULL, output TEXT
          );
        """)
        db.execute("INSERT INTO plan VALUES (?)", (canonical(plan),))
    return path


def read_plan(db):
    rows = db.execute("SELECT body FROM plan").fetchall()
    require(len(rows) == 1, "invalid checkpoint plan")
    plan = json.loads(rows[0]["body"])
    require(plan.get("schema") == SCHEMA, "unknown checkpoint schema")
    return plan


def attempts(db, case_id=None):
    if case_id is None:
        return db.execute("SELECT * FROM attempts ORDER BY id").fetchall()
    return db.execute("SELECT * FROM attempts WHERE case_id=? ORDER BY id", (case_id,)).fetchall()


def latest_rows(rows):
    return {r["case_id"]: r for r in rows}


def usage(rows, rates):
    calls = sum(r["charged_calls"] for r in rows)
    tokens = 0
    usd = 0.0
    usage_unknown = False
    cost_unknown = False
    for row in rows:
        out = json.loads(row["output"]) if row["output"] else {}
        cs = out.get("calls", [])
        if (not cs or len(cs) != row["charged_calls"] or not all(
                c.get("usage_known") is True and type(c.get("in")) is int and c["in"] >= 0
                and type(c.get("out")) is int and c["out"] >= 0 for c in cs)):
            usage_unknown = True
        # 既知の使用量だけは、失敗を含めて残す。
        tokens += sum(c["in"] + c["out"] for c in cs if c.get("usage_known") is True
                      and type(c.get("in")) is int and c["in"] >= 0
                      and type(c.get("out")) is int and c["out"] >= 0)
        # 部分成功したケースでも既知の呼出費用を捨てない。未知分は別扱い。
        if rates is None or not cs or len(cs) != row["charged_calls"]:
            cost_unknown = True
        for call in cs:
            if (rates is None or call.get("usage_known") is not True
                    or call.get("cached") or call.get("cache_write")
                    or not all(type(call.get(k)) is int and call[k] >= 0 for k in ("in", "out"))):
                cost_unknown = True
            else:
                usd += (call["in"] * rates["in"] + call["out"] * rates["out"]) / 1e6
    return {"charged_calls": calls, "known_tokens": tokens, "known_estimated_usd": round(usd, 9),
            "usage_unknown": usage_unknown, "cost_unknown": cost_unknown}


def status(db):
    plan = read_plan(db)
    cases, _ = dataset(plan["dataset_path"], plan["dataset_sha256"])
    rows = attempts(db)
    latest = latest_rows(rows)
    done = sum(r["status"] == "SUCCESS" for r in latest.values())
    held = sum(r["status"] == "HOLD" for r in latest.values())
    interrupted = sum(r["status"] == "STARTED" for r in latest.values())
    return {"cases": len(cases), "completed": done, "held": held, "interrupted": interrupted,
            "pending": len(cases) - len(latest), "attempts": len(rows),
            "max_total_calls": plan["max_total_calls"], **usage(rows, plan["rates"]),
            "segments": [dict(r) for r in db.execute("SELECT * FROM segments ORDER BY id")]}


def start_segment(db, *, call_cap, token_threshold=None, usd_threshold=None,
                  retry_failed=False, confirm_window=False):
    require(confirm_window, "confirm authorized usage window before starting")
    require(type(call_cap) is int and call_cap >= MAX_PER_CASE, "call cap must be >= 2")
    require(token_threshold is None or (type(token_threshold) is int and token_threshold > 0),
            "invalid token threshold")
    require(usd_threshold is None or (nonnegative(usd_threshold) and usd_threshold > 0),
            "invalid estimated cost threshold")
    with transaction(db):
        plan = read_plan(db)
        require(usd_threshold is None or plan["rates"] is not None, "explicit price reference required")
        rows = attempts(db)
        require(not any(r["status"] == "STARTED" for r in rows),
                "interrupted attempt: verify workers stopped and use recover")
        require(retry_failed or not any(r["status"] == "HOLD" for r in latest_rows(rows).values()),
                "unresolved case: explicit retry-failed required")
        require(usage(rows, plan["rates"])["charged_calls"] + MAX_PER_CASE <= plan["max_total_calls"],
                "total call cap exhausted")
        db.execute("UPDATE segments SET status='CLOSED', reason='superseded' WHERE status='ACTIVE'")
        cur = db.execute("INSERT INTO segments(status,call_cap,token_threshold,usd_threshold,retry_failed,created) "
                         "VALUES ('ACTIVE',?,?,?,?,?)",
                         (call_cap, token_threshold, usd_threshold, int(retry_failed), now()))
        return cur.lastrowid


def recover(db, *, acknowledge_unknown=False):
    # 必ず旧Promptfooプロセスが停止したことを人が確認してから実行する。
    require(acknowledge_unknown, "explicit acknowledgement of uncertain calls required")
    with transaction(db):
        rows = [r for r in attempts(db) if r["status"] == "STARTED"]
        require(bool(rows), "no interrupted attempt")
        for row in rows:
            out = {"error": "interrupted attempt; usage unknown", "is_violation": None,
                   "calls": [], "cost_usd": None, "latency_sec": None,
                   "uncertain_attempt": True}
            db.execute("UPDATE attempts SET status='HOLD', output=? WHERE id=?",
                       (canonical(out), row["id"]))
        db.execute("UPDATE segments SET status='HOLD', reason='interrupted attempt' WHERE status='ACTIVE'")
        return len(rows)


def stop_segment(db, segment, reason):
    db.execute("UPDATE segments SET status='HOLD', reason=? WHERE id=? AND status='ACTIVE'",
               (reason, segment))


def stopped(reason):
    return {"error": reason, "is_violation": None, "article_id": None, "confidence": None,
            "method": None, "latency_sec": None, "attempts": 0, "p_warn": None,
            "article_top3": None, "calls": [], "cost_usd": None, "failed_calls": 0,
            "usage_complete": False, "checkpoint_status": "HOLD"}


def combined(rows, plan):
    """成功予測は最後の成功を使い、先行失敗の費用・呼出・時間を捨てない。"""
    last = rows[-1]
    if last["status"] != "SUCCESS":
        return stopped("checkpoint case not completed")
    out = json.loads(last["output"])
    previous = [json.loads(r["output"]) if r["output"] else {} for r in rows]
    totals = usage(rows, plan["rates"])
    out["calls"] = [c for p in previous for c in p.get("calls", [])]
    out["attempts"] = len(rows)
    out["failed_calls"] = sum(c.get("status") != "ok" for c in out["calls"])
    out["usage_complete"] = not totals["usage_unknown"]
    out["cost_usd"] = None if totals["cost_unknown"] else totals["known_estimated_usd"]
    out["latency_sec"] = round(sum(p["latency_sec"] for p in previous), 6) if all(
        nonnegative(p.get("latency_sec")) for p in previous) else None
    out["checkpoint_status"] = "SUCCESS"
    out["checkpoint_charged_calls"] = totals["charged_calls"]
    out["checkpoint_uncertain_calls"] = totals["charged_calls"] - len(out["calls"])
    return out


def valid_calls(out, plan):
    cs = out.get("calls") if isinstance(out, dict) else None
    return (isinstance(cs, list) and 1 <= len(cs) <= MAX_PER_CASE and all(
        isinstance(c, dict) and c.get("api") == "bedrock"
        and c.get("model") == plan["model"] and c.get("region") == plan["region"]
        and c.get("status") in ("ok", "error") for c in cs))


def classify(out, plan):
    """第2段階のフォールバックを成功と誤認しない。未知使用量も停止対象。"""
    if not isinstance(out, dict) or not valid_calls(out, plan):
        return False, MAX_PER_CASE
    cs = out["calls"]
    success = (out.get("error") is None and type(out.get("is_violation")) is bool
               and out.get("method") == "Bedrock"
               and len(cs) == (2 if out["is_violation"] else 1)
               and all(c.get("status") == "ok" and c.get("usage_known") is True
                       and type(c.get("in")) is int and c["in"] >= 0
                       and type(c.get("out")) is int and c["out"] >= 0 for c in cs))
    return success, len(cs)


def guarded_case(db, segment, case_id, text, invoke):
    """通信前に2回分を確保しSTARTEDを永続化。成功行だけ再利用する。"""
    plan = read_plan(db)
    cases, _ = dataset(plan["dataset_path"], plan["dataset_sha256"])
    expected = {c["vars"]["id"]: c["vars"]["text"] for c in cases}
    require(case_id in expected and text == expected[case_id], "case identity/text mismatch")
    with transaction(db):
        seg = db.execute("SELECT * FROM segments WHERE id=?", (segment,)).fetchone()
        require(seg is not None, "unknown segment")
        old = attempts(db, case_id)
        if old and old[-1]["status"] == "SUCCESS":
            return combined(old, plan)
        if seg["status"] != "ACTIVE":
            return stopped("checkpoint segment stopped")
        rows = attempts(db)
        if any(r["status"] == "STARTED" for r in rows):
            return stopped("another or interrupted attempt is in flight")
        if old and (not seg["retry_failed"] or old[-1]["segment"] == segment):
            stop_segment(db, segment, "explicit retry needed")
            return stopped("explicit retry needed")
        total = usage(rows, plan["rates"])
        current = usage([r for r in rows if r["segment"] == segment], plan["rates"])
        reason = None
        if total["charged_calls"] + MAX_PER_CASE > plan["max_total_calls"]:
            reason = "total call cap"
        elif current["charged_calls"] + MAX_PER_CASE > seg["call_cap"]:
            reason = "segment call cap"
        elif current["usage_unknown"]:
            reason = "unknown token usage"
        elif seg["token_threshold"] is not None and current["known_tokens"] >= seg["token_threshold"]:
            reason = "token stop threshold"
        elif seg["usd_threshold"] is not None and (
                current["cost_unknown"] or current["known_estimated_usd"] >= seg["usd_threshold"]):
            reason = "estimated cost stop threshold or unknown price"
        if reason:
            stop_segment(db, segment, reason)
            return stopped(reason)
        attempt = db.execute("INSERT INTO attempts(segment,case_id,status,charged_calls,created) "
                             "VALUES (?,?,'STARTED',?,?)",
                             (segment, case_id, MAX_PER_CASE, now())).lastrowid

    # ここで停止した場合はSTARTEDのまま。推論の成否・費用は未知とする。
    try:
        out = invoke(text)
        success, charged = classify(out, plan)
        if not valid_calls(out, plan):
            out = stopped("incomplete call evidence")
            out["uncertain_attempt"] = True
        raw = canonical(out)
    except Exception as exc:
        out = stopped("checkpoint invocation failed: " + type(exc).__name__)
        out["uncertain_attempt"] = True
        raw, success, charged = canonical(out), False, MAX_PER_CASE

    with transaction(db):
        cur = db.execute("UPDATE attempts SET status=?,charged_calls=?,output=? "
                         "WHERE id=? AND status='STARTED'",
                         ("SUCCESS" if success else "HOLD", charged, raw, attempt))
        require(cur.rowcount == 1, "attempt changed during execution")
        if not success:
            stop_segment(db, segment, "first failed or incomplete case")
            result = stopped("checkpoint inference failed; inspect local receipt")
            result["calls"] = out.get("calls", [])
            result["failed_calls"] = sum(c.get("status") != "ok" for c in result["calls"])
            result["checkpoint_charged_calls"] = charged
            return result
        if sum(r["status"] == "SUCCESS" for r in latest_rows(attempts(db)).values()) == len(cases):
            db.execute("UPDATE segments SET status='COMPLETE', reason='all cases saved' WHERE id=?",
                       (segment,))
        return combined(attempts(db, case_id), plan)


def live_invoke(plan, text):
    # 呼出先・認証主体は明示。環境変数のリージョン/プロファイルへフォールバックしない。
    import boto3
    from botocore.config import Config
    import harness

    require(plan["evidence_kind"] == "declared_live" and plan["region"] == REGION
            and plan["model"] == MODEL, "live direct model/region mismatch")
    session = boto3.Session(profile_name=plan["profile"], region_name=REGION)
    config = Config(connect_timeout=10, read_timeout=60,
                    retries={"total_max_attempts": 1, "mode": "standard"})
    ident = session.client("sts", config=config, endpoint_url="https://sts.ap-northeast-1.amazonaws.com").get_caller_identity()
    require(ident["Account"] == plan["account"] and
            ":assumed-role/AWSReservedSSO_Student_" in ident["Arn"], "course identity mismatch")
    runtime = session.client("bedrock-runtime", config=config,
                             endpoint_url="https://bedrock-runtime.ap-northeast-1.amazonaws.com")

    class BoundedRuntime:
        meta = runtime.meta
        count = 0

        def converse(self, **request):
            require(self.count < MAX_PER_CASE, "case call cap exceeded")
            require(request.get("modelId") == MODEL
                    and request.get("inferenceConfig") == {"maxTokens": MAX_OUTPUT_TOKENS, "temperature": 0.0},
                    "request settings mismatch")
            self.count += 1
            return runtime.converse(**request)

    wrapper = BoundedRuntime()
    rates = {} if plan["rates"] is None else {REGION: {MODEL: plan["rates"]}}
    old = os.environ.get("BEDROCK_PRICES_JSON")
    os.environ["BEDROCK_PRICES_JSON"] = canonical(rates)
    try:
        return harness._detect_bedrock(text, MODEL, 0, False,
            client_factory=lambda **kw: harness.BedrockChatClient(
                wrapper, max_tokens=MAX_OUTPUT_TOKENS, temperature=0.0, **kw))
    finally:
        if old is None:
            os.environ.pop("BEDROCK_PRICES_JSON", None)
        else:
            os.environ["BEDROCK_PRICES_JSON"] = old


def provider_response(out):
    resp = {"output": out}
    if out.get("usage_complete"):
        ins = sum(c["in"] for c in out["calls"])
        outs = sum(c["out"] for c in out["calls"])
        resp["tokenUsage"] = {"prompt": ins, "completion": outs, "total": ins + outs,
                              "cached": sum(c.get("cached", 0) or 0 for c in out["calls"])}
    if out.get("cost_usd") is not None:
        resp["cost"] = out["cost_usd"]
    if nonnegative(out.get("latency_sec")):
        resp["latencyMs"] = int(out["latency_sec"] * 1000)
    return resp


def call_api(prompt, options, context):
    """Promptfoo専用provider。環境変数がない場合はAWSを呼ばず停止する。"""
    try:
        path = os.environ["PJT04_CHECKPOINT_DB"]
        segment = int(os.environ["PJT04_CHECKPOINT_SEGMENT"])
        with connection(path) as db:
            plan = read_plan(db)
            require(plan["engine"] == fingerprint(), "evaluation engine changed")
            cases, _ = dataset(plan["dataset_path"], plan["dataset_sha256"])
            v = (context or {}).get("vars", {})
            matches = [c["vars"] for c in cases if c["vars"]["id"] == v.get("id")]
            require(len(matches) == 1 and all(v.get(k) == matches[0].get(k) for k in
                ("id", "text", "scenario_id", "language", "expected_is_violation", "expected_article"))
                and type(v.get("expected_is_violation")) is bool, "Promptfoo case mismatch")
            def invoke(text):
                require(plan["evidence_kind"] == "declared_live", "synthetic plan cannot call AWS")
                return live_invoke(plan, text)
            out = guarded_case(db, segment, v["id"], prompt, invoke)
            # 合成原票をネイティブPromptfooで試験する場合も実測方式に偽装しない。
            if plan["evidence_kind"] != "declared_live" and out.get("method"):
                out["method"] = "SyntheticCheckpoint"
            out["checkpoint_evidence_kind"] = plan["evidence_kind"]
            out["checkpoint_plan_sha256"] = sha(canonical(plan).encode("utf-8"))
            return provider_response(out)
    except Exception as exc:
        # 1件の入力・版不一致も当該セグメントを止める。別セグメントは操作しない。
        if "path" in locals() and "segment" in locals():
            try:
                with connection(path) as db, transaction(db):
                    stop_segment(db, segment, "provider guard failure")
            except Exception:
                pass
        return provider_response(stopped("checkpoint provider guard: " + type(exc).__name__))


def verify_results(db, raw):
    """ネイティブPromptfooの最終原票を全ケースの保存済み結果と照合する。"""
    from validate_bedrock_run import validate_run
    plan = read_plan(db)
    require(plan["evidence_kind"] == "declared_live", "synthetic evidence is not official B0")
    cases, _ = dataset(plan["dataset_path"], plan["dataset_sha256"])
    receipt = json.loads(raw)
    items = receipt["results"]["results"]
    require(isinstance(items, list) and len(items) == len(cases), "incomplete Promptfoo receipt")
    require(receipt.get("synthetic") is not True, "synthetic receipt")
    by_id = {c["vars"]["id"]: c["vars"] for c in cases}
    plan_sha = sha(canonical(plan).encode("utf-8"))
    seen = set()
    for item in items:
        v = item.get("vars", {})
        cid = v.get("id")
        require(cid in by_id and cid not in seen, "receipt case mismatch")
        seen.add(cid)
        rows = attempts(db, cid)
        require(bool(rows) and rows[-1]["status"] == "SUCCESS", "checkpoint case unresolved")
        expected = combined(rows, plan)
        expected["checkpoint_evidence_kind"] = plan["evidence_kind"]
        expected["checkpoint_plan_sha256"] = plan_sha
        require((item.get("response") or {}).get("output") == expected,
                "receipt does not match saved result")
    report = validate_run(cases, items, plan["model"], plan["region"])
    require(report["prediction_complete"], "official receipt incomplete")
    report.update(plan_sha256=plan_sha, receipt_sha256=sha(raw),
                  dataset_sha256=plan["dataset_sha256"], checkpoint=usage(attempts(db), plan["rates"]),
                  evidence_kind=plan["evidence_kind"])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init")
    init.add_argument("--dataset", type=Path, required=True)
    init.add_argument("--profile", required=True)
    init.add_argument("--account", required=True)
    init.add_argument("--max-total-calls", type=int, required=True)
    init.add_argument("--input-price", type=float)
    init.add_argument("--output-price", type=float)
    start = sub.add_parser("start")
    start.add_argument("--max-calls", type=int, required=True)
    start.add_argument("--token-threshold", type=int)
    start.add_argument("--usd-threshold", type=float)
    start.add_argument("--retry-failed", action="store_true")
    start.add_argument("--confirmed-window", action="store_true")
    sub.add_parser("status")
    verify = sub.add_parser("verify-results")
    verify.add_argument("--results", type=Path, required=True)
    rec = sub.add_parser("recover")
    rec.add_argument("--acknowledge-unknown-spend", action="store_true")
    args = parser.parse_args()
    if args.command == "init":
        cases, digest = dataset(args.dataset)
        require(re.fullmatch(r"\d{12}", args.account) is not None and bool(args.profile.strip()),
                "course account/profile required")
        require(args.max_total_calls >= MAX_PER_CASE, "invalid total call cap")
        rates = None
        if args.input_price is not None or args.output_price is not None:
            require(nonnegative(args.input_price) and nonnegative(args.output_price), "both prices required")
            rates = {"in": args.input_price, "out": args.output_price}
        plan = {"schema": SCHEMA, "evidence_kind": "declared_live", "dataset_path": str(args.dataset.resolve()),
                "dataset_sha256": digest, "engine": fingerprint(), "account": args.account,
                "profile": args.profile, "model": MODEL, "region": REGION, "max_total_calls": args.max_total_calls,
                "rates": rates, "max_output_tokens": MAX_OUTPUT_TOKENS, "temperature": 0.0,
                "sdk_attempts": 1, "case_retries": 0, "created": now()}
        init_db(args.db, plan)
        print(canonical({"initialized": True, "cases": len(cases), "dataset_sha256": digest,
                         "plan_sha256": sha(canonical(plan).encode("utf-8"))}))
        return 0
    with connection(args.db) as db:
        if args.command == "start":
            plan = read_plan(db)
            require(plan["engine"] == fingerprint(), "evaluation engine changed")
            dataset(plan["dataset_path"], plan["dataset_sha256"])
            segment = start_segment(db, call_cap=args.max_calls, token_threshold=args.token_threshold,
                                    usd_threshold=args.usd_threshold, retry_failed=args.retry_failed,
                                    confirm_window=args.confirmed_window)
            print(canonical({"segment": segment, "aws_calls": 0}))
        elif args.command == "verify-results":
            print(canonical(verify_results(db, args.results.read_bytes())))
        elif args.command == "recover":
            print(canonical({"recovered": recover(db, acknowledge_unknown=args.acknowledge_unknown_spend)}))
        else:
            print(canonical(status(db)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
