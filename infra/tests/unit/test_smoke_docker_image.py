"""実Dockerを使わないローカルビルド検査コマンドの契約試験。"""
from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import smoke_docker_image as smoke


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init")
    git(root, "config", "user.name", "Synthetic Test")
    git(root, "config", "user.email", "test@example.invalid")
    sources = {
        "Dockerfile": "FROM scratch", "requirements.txt": "", ".dockerignore": "*.pyc",
        "common/shared.py": "value=1", "app_batch/handler.py": "value=2",
        "app_inspect/handler.py": "value=3", "app_alert/handler.py": "value=4",
    }
    for name, value in sources.items():
        p = root / "lambda" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value, encoding="utf-8")
    git(root, "add", "lambda")
    git(root, "commit", "-m", "synthetic source")
    return root


def test_prepare_context_uses_committed_sources_only(repo, tmp_path):
    # 未追跡ファイル・作業コピーの変更を混入させない。
    (repo/"lambda/common/.env").write_text("synthetic-secret")
    (repo/"lambda/app_batch/handler.py").write_text("modified")
    target = tmp_path/"export"
    target.mkdir()
    src, count = smoke.prepare_context(repo, "HEAD", "app_batch", target)
    assert count == 6
    assert (src/"app_batch/handler.py").read_text() == "value=2"
    assert (src/"app_inspect/handler.py").is_file()
    assert not (src/"app_alert").exists()
    assert not (src/"common/.env").exists()


def test_single_app_excludes_unneeded_apps(repo, tmp_path):
    target = tmp_path/"export"
    target.mkdir()
    src, count = smoke.prepare_context(repo, "HEAD", "app_alert", target)
    assert count == 5
    assert not (src/"app_inspect").exists()


def test_wrong_daemon_stops_before_build(repo):
    actual = smoke.command

    def run(args, **kwargs):
        if args[0] == "git":
            return actual(args, **kwargs)
        assert args[:2] == ["docker", "info"]
        return SimpleNamespace(stdout=b"windows/amd64\n")

    with patch.object(smoke, "command", side_effect=run), \
         pytest.raises(ValueError, match="native Linux amd64"):
        smoke.smoke(repo, "app_batch")


@pytest.mark.parametrize("fails", [False, True])
def test_build_run_contract_and_cleanup(repo, fails):
    actual = smoke.command
    calls = []
    cleanups = []

    def run(args, **kwargs):
        if args[0] == "git":
            return actual(args, **kwargs)
        calls.append(args)
        if args[:2] == ["docker", "info"]:
            return SimpleNamespace(stdout=b"linux/x86_64\n")
        if args[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(stdout=b"linux/amd64\n")
        if args[:2] == ["docker", "run"] and fails:
            raise subprocess.CalledProcessError(1, args)
        return SimpleNamespace(stdout=b"")

    def cleanup(args, **kwargs):
        cleanups.append(args)
        return SimpleNamespace(returncode=0)

    # Git実行は元のsubprocess.runを使い、Dockerだけを模擬する。
    original = smoke.subprocess.run

    def dispatch(args, **kwargs):
        return cleanup(args, **kwargs) if args[0]=="docker" else original(args, **kwargs)

    with patch.object(smoke, "command", side_effect=run), \
         patch.object(smoke.subprocess, "run", side_effect=dispatch):
        if fails:
            with pytest.raises(subprocess.CalledProcessError):
                smoke.smoke(repo, "app_batch")
        else:
            assert smoke.smoke(repo, "app_batch")["container_import_verified"]
    build = next(c for c in calls if c[:3]==["docker","buildx","build"])
    invoke = next(c for c in calls if c[:2]==["docker","run"])
    tag = build[build.index("-t")+1]
    assert "--provenance=false" in build and "--load" in build
    assert build[build.index("--platform")+1]=="linux/amd64"
    assert invoke[invoke.index("--network")+1]=="none"
    assert "AWS_ACCESS_KEY_ID=testing" in invoke
    assert "-v" not in invoke and "--mount" not in invoke
    assert cleanups == [["docker","image","rm",tag]]
    assert all("push" not in c for c in calls)
