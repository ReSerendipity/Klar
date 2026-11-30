"""下载 .part TTL：两条下载链路都只清理超期临时文件。"""

import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.integrated_app import download_service
from scripts import download_model


@pytest.mark.parametrize(
    "cleanup",
    [
        pytest.param(download_model._cleanup_stale_parts, id="script"),
        pytest.param(lambda path: download_service._cleanup_stale_parts(str(path)), id="service"),
    ],
)
def test_cleanup_removes_only_stale_part_files(tmp_path: Path, cleanup):
    stale = tmp_path / "weights.safetensors.part"
    fresh = tmp_path / "fresh.safetensors.part"
    formal = tmp_path / "weights.safetensors"
    for path in (stale, fresh, formal):
        path.write_bytes(b"x")
    now = time.time()
    os.utime(stale, (now - 8 * 86400, now - 8 * 86400))
    os.utime(formal, (now - 8 * 86400, now - 8 * 86400))

    assert cleanup(tmp_path) == 1

    assert not stale.exists()
    assert fresh.exists()
    assert formal.exists()


@pytest.mark.parametrize(
    "cleanup",
    [
        pytest.param(download_model._cleanup_stale_parts, id="script"),
        pytest.param(lambda path: download_service._cleanup_stale_parts(str(path)), id="service"),
    ],
)
def test_cleanup_zero_ttl_disables_and_missing_dir_is_noop(tmp_path: Path, cleanup):
    stale = tmp_path / "weights.part"
    stale.write_bytes(b"x")
    old = time.time() - 30 * 86400
    os.utime(stale, (old, old))

    if cleanup is download_model._cleanup_stale_parts:
        assert cleanup(tmp_path, max_age_seconds=0) == 0
    else:
        assert download_service._cleanup_stale_parts(str(tmp_path), max_age_seconds=0) == 0
    assert stale.exists()
    assert cleanup(tmp_path / "missing") == 0


def test_script_download_cleans_stale_parts_before_download(tmp_path: Path, monkeypatch):
    stale = tmp_path / "old.safetensors.part"
    stale.write_bytes(b"old")
    old = time.time() - 8 * 86400
    os.utime(stale, (old, old))

    def fake_download_file(_repo, filename, save_dir, **_kwargs):
        assert not stale.exists(), "下载开始前必须已完成超期 .part 清理"
        (Path(save_dir) / filename).write_bytes(b"new")
        return True

    monkeypatch.setattr(download_model, "_download_file", fake_download_file)
    monkeypatch.setattr(download_model, "write_download_sidecars", lambda *_args: None)
    monkeypatch.setattr(download_model, "warn_on_dual_naming", lambda *_args: None)

    download_model.download_model(
        save_dir=str(tmp_path),
        only_files=["seedvr2_ema_3b_fp16.safetensors"],
        verify_hashes=False,
    )


def test_service_model_install_cleans_stale_parts_before_download(tmp_path: Path, monkeypatch):
    stale = tmp_path / "old.safetensors.part"
    stale.write_bytes(b"old")
    old = time.time() - 8 * 86400
    os.utime(stale, (old, old))
    module = MagicMock()

    def fake_download_model(**_kwargs):
        assert not stale.exists(), "模型下载开始前必须已完成超期 .part 清理"

    module.download_model.side_effect = fake_download_model
    monkeypatch.setattr(download_service, "_load_model_script", lambda: module)

    download_service.install_model("3b/fp8", {"model": {"pretrained_dir": str(tmp_path)}})

    module.download_model.assert_called_once()
