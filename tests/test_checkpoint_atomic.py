"""checkpoint 原子写与失败清理回归测试。"""

import json
from pathlib import Path

import pytest

from app.integrated_app import checkpoint as checkpoint_module
from app.integrated_app.checkpoint import TaskCheckpoint


def _save(manager: TaskCheckpoint, completed: int = 1) -> None:
    manager.save_checkpoint(
        "atomic-task",
        total=2,
        completed_files=[{"path": "/input.png", "size": 1, "mtime": 2.0}] * completed,
        remaining=["/next.png"],
        config={"resolution": 512},
    )


def test_save_checkpoint_atomically_replaces_old_json(tmp_path: Path):
    manager = TaskCheckpoint(str(tmp_path))
    _save(manager)
    path = manager._path("atomic-task")
    old_created_at = json.loads(path.read_text(encoding="utf-8"))["created_at"]

    _save(manager, completed=2)

    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["completed"] == 2
    assert data["created_at"] == old_created_at
    assert list(tmp_path.iterdir()) == [path]


def test_replace_failure_preserves_old_checkpoint_and_cleans_temp(tmp_path: Path, monkeypatch):
    manager = TaskCheckpoint(str(tmp_path))
    _save(manager)
    path = manager._path("atomic-task")
    old_bytes = path.read_bytes()

    def fail_replace(_src, _dst):
        raise OSError("synthetic replace failure")

    monkeypatch.setattr(checkpoint_module.os, "replace", fail_replace)

    with pytest.raises(OSError, match="synthetic replace failure"):
        _save(manager, completed=2)

    assert path.read_bytes() == old_bytes
    assert list(tmp_path.iterdir()) == [path]


def test_fsync_failure_preserves_old_checkpoint_and_cleans_temp(tmp_path: Path, monkeypatch):
    manager = TaskCheckpoint(str(tmp_path))
    _save(manager)
    path = manager._path("atomic-task")
    old_bytes = path.read_bytes()

    def fail_fsync(_fd):
        raise OSError("synthetic fsync failure")

    monkeypatch.setattr(checkpoint_module.os, "fsync", fail_fsync)

    with pytest.raises(OSError, match="synthetic fsync failure"):
        _save(manager, completed=2)

    assert path.read_bytes() == old_bytes
    assert list(tmp_path.iterdir()) == [path]
