"""系统内存守卫（memory_guard_mode / memory_preload_mode）行为测试。

覆盖：
- warn 模式：超阈值/低于下限只告警，不抛异常；
- enforce 模式：保留旧行为，抛 MemoryError；
- off 模式：完全跳过检查；
- mode 参数覆盖配置；
- 加载前预检 warn/off/enforce 三种行为与可配倍数；
- 配置模型默认值、非法模式拒绝、配置读取失败回退；
- 告警节流。
"""

import logging
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.integrated_app.config_models import InferenceConfig
from app.integrated_app.engines import _memory_utils as mu


def _mem(total_gb: float = 32.0, available_gb: float = 20.0) -> mu.SystemMemory:
    """构造指定总内存/可用内存的 SystemMemory（使用率由二者推导）。"""
    total = int(total_gb * 1024**3)
    available = int(available_gb * 1024**3)
    used = total - available
    return mu.SystemMemory(
        total=total,
        available=available,
        used=used,
        percent=used / total * 100.0 if total else 0.0,
    )


def _patch_guard(
    monkeypatch,
    *,
    mode: str = "warn",
    threshold: float = 0.95,
    min_available_gb: float = 2.0,
    cooldown: float = 0.0,
    preload_mode: str = "warn",
    factor: float = 1.5,
) -> mu.MemoryGuardConfig:
    """把 _load_memory_config 固定成指定快照，避免测试依赖真实 config.yaml。"""
    cfg = mu.MemoryGuardConfig(
        mode=mode,
        threshold=threshold,
        min_available_gb=min_available_gb,
        warn_cooldown_s=cooldown,
        preload_mode=preload_mode,
        preload_safety_factor=factor,
    )
    monkeypatch.setattr(mu, "_load_memory_config", lambda: cfg)
    return cfg


@pytest.fixture(autouse=True)
def _isolate_memory_env(monkeypatch):
    """隔离 GPU 探测、重型诊断与告警节流状态。"""
    mu._memory_warn_last_at.clear()
    monkeypatch.setattr(mu, "is_gpu_device", lambda _device=None: False)
    monkeypatch.setattr(mu, "_force_release_memory", lambda: None)
    monkeypatch.setattr(mu, "_log_memory_diagnostics", lambda: None)
    yield
    mu._memory_warn_last_at.clear()


@pytest.fixture(autouse=True)
def _fast_enforce_sampling(monkeypatch):
    """enforce 模式的 3 次采样在测试里压成 1 次 0 间隔，避免 0.6s 等待。"""
    monkeypatch.setattr(mu, "_MEMORY_SAMPLES", 1)
    monkeypatch.setattr(mu, "_MEMORY_SAMPLE_INTERVAL", 0.0)


class TestCheckMemoryModes:
    def test_warn_mode_does_not_raise_when_over_threshold(self, monkeypatch, caplog):
        _patch_guard(monkeypatch, mode="warn")
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 1.0))

        with caplog.at_level(logging.WARNING, logger=mu.logger.name):
            usage = mu._check_memory()

        assert usage == pytest.approx(31.0 / 32.0)
        assert any("内存守卫/warn" in record.message for record in caplog.records)
        assert not any(record.levelno >= logging.ERROR for record in caplog.records)

    def test_warn_mode_triggers_on_available_floor_only(self, monkeypatch, caplog):
        # 使用率 90% < 95% 阈值，但可用 1.8GB < 2.0GB 下限
        _patch_guard(monkeypatch, mode="warn", min_available_gb=2.0)
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(18.0, 1.8))

        with caplog.at_level(logging.WARNING, logger=mu.logger.name):
            mu._check_memory()

        assert any("下限 2.0GB" in record.message for record in caplog.records)

    def test_enforce_mode_raises_memory_error(self, monkeypatch):
        _patch_guard(monkeypatch, mode="enforce")
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 1.0))

        with pytest.raises(MemoryError, match="必须立即终止模型"):
            mu._check_memory()

    def test_off_mode_skips_check_even_at_extreme_pressure(self, monkeypatch):
        _patch_guard(monkeypatch, mode="off")
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 0.1))

        # 0.1GB 可用远低于任何阈值，off 模式仍不告警不抛异常
        assert mu._check_memory() == pytest.approx(31.9 / 32.0)

    def test_mode_argument_overrides_config(self, monkeypatch):
        _patch_guard(monkeypatch, mode="warn")
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 1.0))

        with pytest.raises(MemoryError, match="必须立即终止模型"):
            mu._check_memory(mode="enforce")

    def test_below_threshold_returns_usage_without_warning(self, monkeypatch, caplog):
        _patch_guard(monkeypatch, mode="warn")
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 20.0))

        with caplog.at_level(logging.WARNING, logger=mu.logger.name):
            usage = mu._check_memory()

        assert usage == pytest.approx(12.0 / 32.0)
        assert not caplog.records

    def test_warn_mode_cleanup_is_throttled_with_usage_warning(self, monkeypatch):
        cleanup_calls = []
        _patch_guard(monkeypatch, mode="warn", cooldown=3600.0)
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 1.0))
        monkeypatch.setattr(mu, "_reclaim_memory", lambda: cleanup_calls.append(1))

        mu._check_memory()
        mu._check_memory()

        # 第二次检查仍在 cooldown 内：既不重复告警，也不重复做 gc/empty_cache
        assert cleanup_calls == [1]


class TestCheckMemoryBeforeLoad:
    def test_warn_mode_continues_when_insufficient(self, monkeypatch, caplog):
        _patch_guard(monkeypatch, preload_mode="warn", factor=1.5)
        monkeypatch.setattr(mu, "_estimate_model_size_gb", lambda _path: 10.0)
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 5.0))

        with caplog.at_level(logging.WARNING, logger=mu.logger.name):
            mu._check_memory_before_load("dummy.safetensors", "DiT")

        assert any("内存预检/warn" in record.message for record in caplog.records)
        assert any("仍继续加载 DiT" in record.message for record in caplog.records)

    def test_enforce_mode_raises_when_insufficient(self, monkeypatch):
        _patch_guard(monkeypatch, preload_mode="enforce", factor=1.5)
        monkeypatch.setattr(mu, "_estimate_model_size_gb", lambda _path: 10.0)
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 5.0))

        with pytest.raises(MemoryError, match="不足以加载 DiT"):
            mu._check_memory_before_load("dummy.safetensors", "DiT")

    def test_off_mode_skips_without_touching_memory_api(self, monkeypatch):
        _patch_guard(monkeypatch, preload_mode="off")

        def _must_not_call():
            raise AssertionError("memory_preload_mode=off 时不应查询系统内存")

        monkeypatch.setattr(mu, "_get_system_memory", _must_not_call)
        mu._check_memory_before_load("dummy.safetensors", "VAE")

    def test_custom_safety_factor_is_used(self, monkeypatch, caplog):
        _patch_guard(monkeypatch, preload_mode="warn", factor=1.0)
        monkeypatch.setattr(mu, "_estimate_model_size_gb", lambda _path: 10.0)
        # 可用 10GB == 模型 10GB × 1.0，刚好满足
        monkeypatch.setattr(mu, "_get_system_memory", lambda: _mem(32.0, 11.0))

        with caplog.at_level(logging.WARNING, logger=mu.logger.name):
            mu._check_memory_before_load("dummy.safetensors", "DiT")

        assert not [r for r in caplog.records if "内存预检/warn" in r.message]


class TestMemoryConfig:
    def test_inference_config_defaults_are_warn(self):
        cfg = InferenceConfig()
        assert cfg.memory_guard_mode == "warn"
        assert cfg.memory_preload_mode == "warn"
        assert cfg.video_segment_memory_mode == "warn"
        assert cfg.memory_warn_cooldown_s == 30.0
        assert cfg.memory_preload_safety_factor == 1.5

    def test_inference_config_rejects_unknown_mode(self):
        with pytest.raises(ValidationError):
            InferenceConfig(memory_guard_mode="bogus")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            InferenceConfig(video_segment_memory_mode="bogus")  # type: ignore[arg-type]

    def test_load_config_normalizes_legacy_values(self, monkeypatch):
        legacy = SimpleNamespace(
            memory_guard_mode="WARN",
            memory_threshold=0.9,
            memory_min_available_gb=1.0,
            memory_warn_cooldown_s=10.0,
            memory_preload_mode="Enforce",
            memory_preload_safety_factor=2.0,
            video_segment_memory_mode="OFF",
        )
        fake = SimpleNamespace(inference=legacy)
        with patch("app.integrated_app.config.get_app_config", return_value=fake):
            cfg = mu._load_memory_config()

        assert cfg.mode == "warn"
        assert cfg.preload_mode == "enforce"
        assert cfg.video_segment_mode == "off"
        assert cfg.threshold == 0.9
        assert cfg.preload_safety_factor == 2.0

    def test_load_config_falls_back_to_defaults_on_failure(self, monkeypatch):
        with patch("app.integrated_app.config.get_app_config", side_effect=RuntimeError("boom")):
            cfg = mu._load_memory_config()

        assert cfg.mode == "warn"
        assert cfg.preload_mode == "warn"
        assert cfg.video_segment_mode == "warn"
        assert cfg.threshold == 0.95
        assert cfg.min_available_gb == 2.0


class TestWarnThrottle:
    def test_same_key_is_throttled_within_cooldown(self):
        assert mu._warn_memory_throttled("k", "first", 3600.0) is True
        assert mu._warn_memory_throttled("k", "second", 3600.0) is False

    def test_different_keys_are_independent(self):
        assert mu._warn_memory_throttled("a", "a", 3600.0) is True
        assert mu._warn_memory_throttled("b", "b", 3600.0) is True
