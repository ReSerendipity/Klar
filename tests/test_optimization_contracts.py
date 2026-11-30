"""优化模块的引擎产物与路线图状态契约测试。"""

from __future__ import annotations

import pytest
import torch

from app.integrated_app.engine_interface import RestoreResult
from app.integrated_app.optimization.engine.engine_scheduler import Upscaler, UpscaleResult
from app.integrated_app.optimization.roadmap import ImplementationStatus, get_all_features


class _StubUpscaler(Upscaler):
    engine_name = "stub"

    def __init__(self, result: UpscaleResult):
        self.result = result

    def do_upscale(self, input_path: str, output_path: str, **kwargs) -> UpscaleResult:
        return self.result

    def is_available(self) -> bool:
        return True

    def get_info(self) -> dict:
        return {"name": self.engine_name}


def _assert_invalid_artifact(result: UpscaleResult, original_output_path: str | None) -> None:
    assert result.success is False
    assert "未生成有效产物" in (result.error or "")
    assert result.metadata["engine"] == "stub"
    assert result.metadata["output_path"] == original_output_path


@pytest.mark.parametrize("output_path", [None, "", "   "])
def test_success_without_artifact_is_rejected(tmp_path, output_path):
    engine_result = UpscaleResult(
        success=True,
        output_path=output_path,
        metadata={"faces_detected": 0},
    )

    result = _StubUpscaler(engine_result).upscale(
        str(tmp_path / "input.png"),
        str(tmp_path / "requested.png"),
    )

    _assert_invalid_artifact(result, output_path)
    assert result.metadata["faces_detected"] == 0


def test_nonexistent_output_is_rejected(tmp_path):
    missing_output = tmp_path / "missing.png"
    engine_result = UpscaleResult(success=True, output_path=str(missing_output))

    result = _StubUpscaler(engine_result).upscale(
        str(tmp_path / "input.png"),
        str(tmp_path / "requested.png"),
    )

    _assert_invalid_artifact(result, str(missing_output))


def test_empty_output_file_is_rejected(tmp_path):
    empty_output = tmp_path / "empty.png"
    empty_output.touch()
    engine_result = UpscaleResult(success=True, output_path=str(empty_output))

    result = _StubUpscaler(engine_result).upscale(
        str(tmp_path / "input.png"),
        str(tmp_path / "requested.png"),
    )

    _assert_invalid_artifact(result, str(empty_output))


def test_output_equal_to_input_is_rejected(tmp_path):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"input")
    engine_result = UpscaleResult(success=True, output_path=str(input_path))

    result = _StubUpscaler(engine_result).upscale(
        str(input_path),
        str(tmp_path / "requested.png"),
    )

    _assert_invalid_artifact(result, str(input_path))


def test_valid_output_file_is_accepted_without_rewriting_path(tmp_path):
    actual_output = tmp_path / "actual.png"
    actual_output.write_bytes(b"restored")
    engine_result = UpscaleResult(
        success=True,
        output_path=str(actual_output),
        metadata={"engine_metadata": "preserved"},
    )

    result = _StubUpscaler(engine_result).upscale(
        str(tmp_path / "input.png"),
        str(tmp_path / "requested.png"),
    )

    assert result is engine_result
    assert result.output_path == str(actual_output)
    assert result.metadata == {"engine_metadata": "preserved"}


def test_restore_result_without_output_tensor_is_supported(tmp_path):
    actual_output = tmp_path / "actual.png"
    actual_output.write_bytes(b"restored")
    engine_result = RestoreResult(success=True, output_path=str(actual_output), processing_time=1.0)

    result = _StubUpscaler(engine_result).upscale(
        str(tmp_path / "input.png"),
        str(tmp_path / "requested.png"),
    )

    assert result is engine_result
    assert result.success is True


def test_output_tensor_is_accepted(tmp_path):
    input_path = tmp_path / "input.png"
    input_path.write_bytes(b"input")
    engine_result = UpscaleResult(
        success=True,
        output_path=str(input_path),
        output_tensor=torch.tensor([1.0]),
    )

    result = _StubUpscaler(engine_result).upscale(
        str(input_path),
        str(tmp_path / "requested.png"),
    )

    assert result is engine_result


@pytest.mark.parametrize(
    "suggestion",
    [
        "CPU/轻量级引擎",
        "DiffBIR 图像修复引擎",
        "人脸修复引擎",
        "动漫专用引擎",
        "着色引擎",
        "压缩视频专用引擎",
        "Video Inpainting 引擎",
    ],
)
def test_specialized_engine_roadmap_items_are_framework_done(suggestion):
    matches = [feature for feature in get_all_features() if feature.suggestion == suggestion]

    assert len(matches) == 1
    assert matches[0].status is ImplementationStatus.FRAMEWORK_DONE
