"""Docker不要のアセット検査回帰。実ソース・秘密情報をテストデータに含めない。"""
import pytest

from check_docker_assets import APPS, ROOT_FILES, expected_files, verify_asset_files


def test_expected_batch_contains_inspect():
    tracked = ROOT_FILES | {app+"/handler.py" for app in APPS} | {"common/data/rules.json"}
    assert expected_files(tracked,"app_batch") == ROOT_FILES | {
        "app_batch/handler.py","app_inspect/handler.py","common/data/rules.json"}
    assert expected_files(tracked,"app_inspect") == ROOT_FILES | {
        "app_inspect/handler.py","common/data/rules.json"}


def test_unknown_application():
    with pytest.raises(ValueError, match="unknown application"):
        expected_files(ROOT_FILES,"unknown")


@pytest.fixture
def dirs(tmp_path):
    src, asset = tmp_path/"source", tmp_path/"asset"
    for d in (src,asset):
        d.mkdir()
        (d/"common").mkdir()
        (d/"Dockerfile").write_text("synthetic")
        (d/"common"/"module.py").write_text("value=1")
    return src,asset,{"Dockerfile","common/module.py"}


def test_matching_inventory_and_content(dirs):
    src,asset,expected=dirs
    verify_asset_files(asset,src,expected)


@pytest.mark.parametrize("name",[".env","__pycache__/synthetic.pyc","extra.json"])
def test_untracked_files_fail_closed(dirs,name):
    src,asset,expected=dirs
    p=asset/name
    p.parent.mkdir(parents=True,exist_ok=True)
    p.write_text("synthetic-only")
    with pytest.raises(ValueError,match="unexpected=1"):
        verify_asset_files(asset,src,expected)


def test_missing_file(dirs):
    src,asset,expected=dirs
    (asset/"common/module.py").unlink()
    with pytest.raises(ValueError,match="missing=1"):
        verify_asset_files(asset,src,expected)


def test_modified_file(dirs):
    src,asset,expected=dirs
    (asset/"common/module.py").write_text("value=2")
    with pytest.raises(ValueError,match="asset content mismatch"):
        verify_asset_files(asset,src,expected)
