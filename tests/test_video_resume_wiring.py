"""段级帧续跑接线测试（评估 P2-6）。

覆盖三层契约：
- 引擎配置层：frames_dir_override / resume_frames 经 kwargs 进入 infer 配置；
- 服务编排层：process_video_task 始终使用任务隔离帧目录 _frames_<task_id>；
- 崩溃恢复层：recover_tasks 对视频任务以 resume_frames=True 重新提交。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.integrated_app.engines.seedvr2_engine import SeedVR2Engine
from app.integrated_app.model_registry import model_registry
from app.integrated_app.services.restore_service import process_video_task


class TestEngineInferConfigThreading:
    def test_frames_dir_override_flows_into_infer_config(self):
        engine = SeedVR2Engine({})
        inf = engine._get_inference_config(frames_dir_override="/tmp/_frames_t1")
        assert inf["frames_dir_override"] == "/tmp/_frames_t1"

    def test_frames_dir_override_defaults_to_empty(self):
        engine = SeedVR2Engine({})
        inf = engine._get_inference_config()
        assert inf["frames_dir_override"] == ""

    def test_resume_frames_flows_into_infer_config(self):
        engine = SeedVR2Engine({})
        assert engine._get_inference_config(resume_frames=True)["resume_frames"] is True
        assert engine._get_inference_config()["resume_frames"] is False


def _make_stubs(task_id: str):
    """构造 run_task_with_state 所需的最小依赖桩"""

    class _Queue:
        def is_cancelled(self, _task_id: str) -> bool:
            return False

    class _Engine:
        def __init__(self):
            self.calls: list[dict] = []

        def set_progress_callback(self, cb):
            return None

        async def infer_video(self, **kwargs):
            self.calls.append(kwargs)
            return MagicMock(success=True, output_path="out.mp4", processing_time=1.0, metadata={})

    engine = _Engine()
    monkey_target = model_registry
    return _Queue(), engine, monkey_target


class TestProcessVideoTaskWiring:
    @pytest.mark.asyncio
    async def test_task_scoped_frames_dir_and_resume_intent(self, monkeypatch):
        from app.integrated_app.config_models import VideoRestoreParams

        queue, engine, _registry = _make_stubs("vt-resume-1")
        monkeypatch.setattr(model_registry, "get_engine", lambda: engine)

        history_db = AsyncMock()
        params = VideoRestoreParams(resolution=720)

        await process_video_task(
            task_id="vt-resume-1",
            record_id=1,
            input_path="input.mp4",
            model_size="3b",
            params=params,
            history_db=history_db,
            task_queue=queue,
        )

        assert len(engine.calls) == 1
        kwargs = engine.calls[0]
        # 帧目录必须任务隔离（P2-6 防跨任务污染）
        assert kwargs["frames_dir_override"].endswith("_frames_vt-resume-1")
        assert "outputs" in kwargs["frames_dir_override"]
        # 默认启用自动重试（build_retry_config 默认 max_retries=3）→ 续跑意图开启，
        # 引擎失败路径保留段帧供重试复用
        assert kwargs["resume_frames"] is True
        # P0-2：tile 参数必须显式透传给引擎，TILE_DECREASE 才能落到 _vae_tiled_config
        assert kwargs["encode_tile_size"] == 1024
        assert kwargs["encode_tile_overlap"] == 128
        assert kwargs["decode_tile_size"] == 1024
        assert kwargs["decode_tile_overlap"] == 128

    @pytest.mark.asyncio
    async def test_recovery_resume_flag_propagates(self, monkeypatch):
        """recover_tasks 必须以 resume_frames=True 重新提交视频任务"""
        from app.integrated_app.config_models import VideoRestoreParams
        from app.integrated_app.routes.restore import recovery as recovery_module

        submitted: list = []

        class _Queue:
            async def submit(self, task_id, factory, on_cancel=None):
                submitted.append((task_id, factory))

        class _TaskRecord:
            task_id = "vt-resume-2"
            record_id = 7

        class _Record:
            id = 7
            task_type = "video"
            input_file = "input.mp4"
            model_size = "3b"
            parameters = VideoRestoreParams(resolution=720).model_dump_json()

        history_db = AsyncMock()
        history_db.get_incomplete_tasks = AsyncMock(return_value=[_TaskRecord()])
        history_db.get_records_by_ids = AsyncMock(return_value=[_Record()])

        monkeypatch.setattr(recovery_module, "process_video_task", AsyncMock(return_value=None))

        recovered = await recovery_module.recover_tasks(history_db, _Queue(), {})
        assert recovered == 1
        assert len(submitted) == 1

        # 手动触发提交的协程工厂，验证 resume_frames=True 传入编排层
        _task_id, factory = submitted[0]
        await factory()
        recovery_module.process_video_task.assert_called_once()
        args, kwargs = recovery_module.process_video_task.call_args
        assert kwargs.get("resume_frames") is True or (len(args) >= 8 and args[7] is True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("max_retries", "expected_resume"), [(0, False), (1, True)])
async def test_batch_video_resume_flag_is_set_from_first_attempt(tmp_path, monkeypatch, max_retries, expected_resume):
    """批量视频首次尝试即按 max_retries 注入 resume_frames，失败后才有帧可续。"""
    from app.integrated_app.history_db import HistoryDB, TaskRecord
    from app.integrated_app.services import restore_service
    from app.integrated_app.services.task_state import task_state_store

    batch_id = f"batch-video-resume-{max_retries}"
    db = HistoryDB(db_path=str(tmp_path / f"{batch_id}.db"))
    await db.initialize()
    await db.create_task(TaskRecord(task_id=batch_id, record_id=0, status="processing"))

    video_path = tmp_path / "input.mp4"
    video_path.write_bytes(b"not-decoded-by-this-wiring-test")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out_file = out_dir / "restored.mp4"
    out_file.write_bytes(b"mp4")

    engine = MagicMock()
    engine.infer_video = AsyncMock(
        return_value=MagicMock(
            success=True,
            output_path=str(out_file),
            processing_time=1.0,
            metadata={"vram_peak_mb": 0.0},
        )
    )
    monkeypatch.setattr(restore_service.model_registry, "get_engine", lambda: engine)
    monkeypatch.setattr(restore_service, "compute_output_mean_luma", lambda _path: None)

    app_config = {
        "retention": {"disk_min_free_gb": 0},
        "runtime": {
            "batch": {"max_retries": max_retries, "retry_base_delay_seconds": 0, "retry_max_delay_seconds": 0},
            "task": {"checkpoint_dir": str(tmp_path / "ckpt")},
        },
        "user_preferences": {"output_path_template": str(out_dir / "restored{ext}")},
    }
    task_state_store.get_cached_or_create(
        batch_id,
        template={
            "task_id": batch_id,
            "type": "batch",
            "media_type": "video",
            "total": 1,
            "completed": 0,
            "failed": 0,
            "current_index": -1,
            "current_file": "",
            "results": [],
            "config": {},
            "use_model_size": "3b",
        },
    )
    try:
        await restore_service.process_batch_background(
            batch_id,
            [str(video_path)],
            "video",
            {"resolution": 720, "max_resolution": 0, "cache_model": False, "seed": 1},
            "3b",
            db,
            MagicMock(is_cancelled=lambda _tid=None: False),
            app_config,
        )
    finally:
        task_state_store.remove(batch_id)
        await db.close()

    engine.infer_video.assert_awaited_once()
    assert engine.infer_video.await_args.kwargs["resume_frames"] is expected_resume
