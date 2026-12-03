"""CDKの合成済みDockerアセットを実ビルド前に検査する。AWS/Docker不要。

追跡対象ファイルとの一致、6関数のアセット対応、amd64指定、依存importを検証。
コンテナビルド、ECR登録、Lambda実行の検証とは区別する。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

APPS = {"app_inspect", "app_alert", "app_oauth", "app_remind",
        "app_batch", "app_admin"}
ROOT_FILES = {"Dockerfile", "requirements.txt", ".dockerignore"}
ASSET_ID = re.compile(r"[0-9a-f]{64}")


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=20).stdout


def tracked_lambda_files(repo):
    # 作業コピーの変更を含むアセットを正本と誤認しない。
    _git(repo, "diff", "--quiet", "HEAD", "--", "lambda/")
    raw = _git(repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", "lambda/")
    paths = {p.decode("utf-8").removeprefix("lambda/")
             for p in raw.split(b"\0") if p}
    if not ROOT_FILES <= paths:
        raise ValueError("tracked root files missing")
    return paths


def expected_files(tracked, app):
    if app not in APPS:
        raise ValueError("unknown application")
    dirs = {app, "common"}
    if app == "app_batch":
        dirs.add("app_inspect")
    return {p for p in tracked if p in ROOT_FILES or p.split("/")[0] in dirs}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_asset_files(asset, source, expected):
    # symlinkや余分なファイルは許容しない。パス・内容はエラーへ出さない。
    if asset.is_symlink() or not asset.is_dir():
        raise ValueError("invalid asset directory")
    entries = list(asset.rglob("*"))
    if any(p.is_symlink() for p in entries):
        raise ValueError("symlink in asset")
    actual = {p.relative_to(asset).as_posix() for p in entries if p.is_file()}
    if actual != expected:
        raise ValueError(f"asset inventory mismatch: missing={len(expected-actual)}, unexpected={len(actual-expected)}")
    for name in sorted(expected):
        original = source / name
        if original.is_symlink() or not original.is_file():
            raise ValueError("invalid source file")
        if _sha(asset / name) != _sha(original):
            raise ValueError("asset content mismatch")


def check_handler_import(asset, app):
    # 元のcheckoutからではなく、各アセットのみをsys.pathへ追加してimport。
    # AWSプロファイルは渡さず、通信や外部プロセス起動も監査フックで拒否する。
    env = {k: v for k, v in os.environ.items()
           if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
                            "TMPDIR", "LANG", "LC_ALL", "SYSTEMDRIVE"}}
    env.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing",
               AWS_SESSION_TOKEN="testing", AWS_DEFAULT_REGION="ap-northeast-1",
               AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
               AWS_SHARED_CREDENTIALS_FILE=os.devnull, OPENAI_API_KEY="test-only")
    code = """
import importlib, pathlib, sys
def audit(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen"}:
        raise RuntimeError("external operation blocked")
sys.addaudithook(audit)
root=pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0,str(root))
module=importlib.import_module(sys.argv[2]+".handler")
assert pathlib.Path(module.__file__).resolve().is_relative_to(root)
assert callable(module.lambda_handler)
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(asset), app],
                            cwd=asset, env=env, capture_output=True, timeout=30)
    if result.returncode:
        raise ValueError(f"isolated handler import failed: {app}")


def verify_assembly(assembly, repo):
    assembly, repo = Path(assembly).resolve(), Path(repo).resolve()
    manifest = json.loads((assembly / "manifest.json").read_bytes())
    if not manifest["artifacts"]["InfraStack"]["environment"].endswith("/ap-northeast-1"):
        raise ValueError("unexpected region")
    assets = json.loads((assembly / "InfraStack.assets.json").read_bytes())["dockerImages"]
    template = json.loads((assembly / "InfraStack.template.json").read_bytes())
    tracked = tracked_lambda_files(repo)
    if len(assets) != len(APPS) or any(not ASSET_ID.fullmatch(k) for k in assets):
        raise ValueError("unexpected docker asset inventory")
    seen_apps, seen_assets, reports = set(), set(), []
    for resource in template["Resources"].values():
        props = resource.get("Properties", {})
        if resource["Type"] != "AWS::Lambda::Function" or props.get("PackageType") != "Image":
            continue
        command = props["ImageConfig"]["Command"]
        if len(command) != 1 or command[0] not in {a+".handler.lambda_handler" for a in APPS}:
            raise ValueError("unexpected handler")
        app = command[0].split(".")[0]
        if app in seen_apps:
            raise ValueError("duplicate handler")
        matches = [k for k in assets if k in json.dumps(props["Code"]["ImageUri"])]
        if len(matches) != 1 or matches[0] in seen_assets:
            raise ValueError("ambiguous or reused asset")
        key = matches[0]
        src = assets[key]["source"]
        if src.get("directory") != "asset."+key or src.get("platform") != "linux/amd64":
            raise ValueError("unexpected asset directory or platform")
        if props.get("Architectures", ["x86_64"]) != ["x86_64"]:
            raise ValueError("unexpected Lambda architecture")
        directory = assembly / src["directory"]
        expected = expected_files(tracked, app)
        verify_asset_files(directory, repo/"lambda", expected)
        check_handler_import(directory, app)
        seen_apps.add(app)
        seen_assets.add(key)
        reports.append({"app": app, "asset": key, "files": len(expected),
                        "platform": "linux/amd64", "source_import": "PASS"})
    if seen_apps != APPS or seen_assets != set(assets):
        raise ValueError("missing handlers or assets")
    return {"commit": _git(repo,"rev-parse","HEAD").decode().strip(),
            "status": "PASS", "assets": sorted(reports,key=lambda x:x["app"]),
            "docker_build_verified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assembly", type=Path, required=True)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    try:
        report = verify_assembly(args.assembly,args.repo)
    except Exception as exc:
        # 生のSDK例外やファイル一覧を出さない。
        print(json.dumps({"status":"FAIL", "error_type":type(exc).__name__,
                          "reason":str(exc) if type(exc) is ValueError else "verification failed"}))
        return 1
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
