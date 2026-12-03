"""追跡済みLambdaソース1種類を実際にDocker buildし、コンテナ内importを検査する。

AWS操作、ECR push、実推論、実ハンドラ呼出しは行わない。
Dockerを利用できる本人の承認済みLinux環境から明示的に実行する。
"""
from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import uuid

from check_docker_assets import APPS, ROOT_FILES, expected_files


def command(args, *, cwd=None, capture=False, timeout=120):
    return subprocess.run(args, cwd=cwd, check=True, timeout=timeout,
                          stdout=subprocess.PIPE if capture else None)


def prepare_context(repo, commit, app, target):
    """git archiveの固定コミットだけを使用し、作業コピーからの混入を防ぐ。"""
    paths = ["lambda/" + f for f in sorted(ROOT_FILES)]
    paths += ["lambda/common", "lambda/" + app]
    if app == "app_batch":
        paths.append("lambda/app_inspect")
    raw = command(["git", "archive", "--format=tar", commit, "--", *paths],
                  cwd=repo, capture=True).stdout
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        members = archive.getmembers()
        if any(not (m.isfile() or m.isdir()) for m in members):
            raise ValueError("unexpected archive member type")
        archive.extractall(target, filter="data")
    src = target / "lambda"
    listed = command(["git", "ls-tree", "-r", "-z", "--name-only", commit,
                      "--", "lambda/"], cwd=repo, capture=True).stdout
    tracked = {p.decode("utf-8").removeprefix("lambda/")
               for p in listed.split(b"\0") if p}
    actual = {p.relative_to(src).as_posix() for p in src.rglob("*") if p.is_file()}
    if actual != expected_files(tracked, app) or not ROOT_FILES <= actual:
        raise ValueError("source inventory mismatch")
    return src, len(actual)


def smoke(repo, app):
    commit = command(["git", "rev-parse", "HEAD"], cwd=repo, capture=True).stdout.decode().strip()
    if app not in APPS:
        raise ValueError("unknown application")
    platform = command(["docker", "info", "--format", "{{.OSType}}/{{.Architecture}}"],
                       capture=True).stdout.decode().strip()
    if platform not in {"linux/x86_64", "linux/amd64"}:
        raise ValueError("native Linux amd64 Docker daemon required")
    command(["docker", "buildx", "version"])
    tag = f"pjt04-local-smoke:{app}-{commit[:8]}-{uuid.uuid4().hex[:12]}"
    # 固有タグ以外のイメージ・キャッシュには触れない。
    created = False
    with tempfile.TemporaryDirectory(prefix="pjt04-image-") as tmp:
        source, files = prepare_context(repo, commit, app, Path(tmp))
        try:
            command(["docker", "buildx", "build", "--platform", "linux/amd64",
                     "--provenance=false", "--load", "-t", tag, str(source)],
                    timeout=900)
            created = True
            actual_platform = command(
                ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", tag],
                capture=True).stdout.decode().strip()
            if actual_platform != "linux/amd64":
                raise ValueError("built image platform mismatch")
            code = ("import importlib,sys; m=importlib.import_module(sys.argv[1]+'.handler'); "
                    "assert callable(m.lambda_handler); print('CONTAINER_IMPORT_PASS')")
            command(["docker", "run", "--rm", "--network", "none",
                     "--platform", "linux/amd64",
                     "-e", "AWS_ACCESS_KEY_ID=testing",
                     "-e", "AWS_SECRET_ACCESS_KEY=testing",
                     "-e", "AWS_SESSION_TOKEN=testing",
                     "-e", "AWS_DEFAULT_REGION=ap-northeast-1",
                     "-e", "AWS_REGION=ap-northeast-1",
                     "-e", "AWS_EC2_METADATA_DISABLED=true",
                     "-e", "OPENAI_API_KEY=test-only",
                     "--entrypoint", "python", tag, "-B", "-c", code, app],
                    timeout=90)
            return {"status":"PASS", "commit":commit, "app":app, "source_files":files,
                    "platform":actual_platform, "docker_build_verified":True,
                    "container_import_verified":True, "aws_deploy_verified":False}
        finally:
            if created:
                # 検証用の固有タグだけを削除。pruneや強制削除はしない。
                subprocess.run(["docker", "image", "rm", tag], check=False, timeout=60)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", choices=sorted(APPS), default="app_batch")
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    try:
        report = smoke(args.repo.resolve(), args.app)
    except Exception as exc:
        print(json.dumps({"status":"FAIL", "app":args.app,
                          "error_type":type(exc).__name__,
                          "docker_build_verified":False}))
        return 1
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
