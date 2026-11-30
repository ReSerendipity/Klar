"""SeedVR2 - SeedVR2 视频/图像修复推理引擎核心实现

本模块实现基于 ByteDance SeedVR2 官方推理逻辑的完整修复引擎，
是 SeedVR2 项目的核心推理模块，继承自 RestoreEngine 抽象基类。

所属项目: SeedVR2 - SeedVR2 视频修复独立应用
核心技术栈: Python 3.10+, PyTorch, CUDA, safetensors, einops, OmegaConf

模块职责:
- 实现 SeedVR2 DiT (Diffusion Transformer) 模型的加载与推理
- 实现 VideoVAE v3 的编解码，支持 tiled VAE 处理高分辨率输入
- 实现 4 阶段流水线: VAE编码 → DiT采样 → VAE解码 → 后处理
- 支持分阶段模型加载/销毁策略，任何时刻内存中最多一个大模型
- 集成 BlockSwap 动态块交换技术，支持低显存 GPU 运行大模型
- 支持蒸馏模式(1步)和标准模式(50步)两种推理模式
- 提供内存监控、显存预检、OOM 自动回退、推理取消等健壮性机制
- 集成多种后处理增强: 颜色校正、小波重建、锐化、文本修复、EXIF复制

初始化流程:
1. 加载 JSON 模型配置和文本嵌入 (~1MB，常驻内存)
2. VAE 和 DiT 大模型采用延迟加载策略，推理时按阶段加载/销毁

推理流水线 (4 阶段):
1. VAE 编码: 像素空间 -> 潜空间 (VAE在GPU, DiT未加载)
2. DiT 采样: 低分辨率潜空间 -> 高分辨率潜空间 (DiT在GPU/BlockSwap, VAE在CPU)
3. VAE 解码: 潜空间 -> 像素空间 (VAE在GPU, DiT已销毁)
4. 后处理: 颜色校正、小波重建、锐化、EXIF复制 (无模型)

内存安全机制:
- 可配置内存守卫: RAM 超阈值默认仅告警并回收内存（memory_guard_mode=warn），
  可切 enforce 恢复旧行为（超阈值终止任务）/ off 完全关闭
- 加载前预检: 默认可用内存 ≥ 模型大小 1.5 倍仅告警（memory_preload_mode=warn），
  可切 enforce 拒绝加载 / off 跳过；倍数 memory_preload_safety_factor 可配
- 分阶段销毁: DiT/VAE 用完立即完全销毁，释放 VRAM+RAM
- BlockSwap: transformer 块动态在 GPU/CPU 间交换，降低峰值显存
- Tiled VAE: 支持分块编解码，自动 tile size 推荐和 OOM 回退
- 推理取消: 支持在阶段切换点取消任务，避免资源泄漏
"""

import gc
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# 环境变量: 防止 diffusers/huggingface 尝试联网导致卡住
os.environ.setdefault("HF_HUB_OFFLINE", "1")
os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

import numpy as np
import torch
from einops import rearrange

try:
    import psutil

    _HAS_PSUTIL = True
except ImportError:
    psutil = None
    _HAS_PSUTIL = False

# 可选导入 - 视频读取
try:
    from torchvision.io.video import read_video  # noqa: F401

    _HAS_TORCHVISION_IO = True
except (ImportError, ModuleNotFoundError):
    read_video = None
    _HAS_TORCHVISION_IO = False

# 添加项目根目录到路径
PROJECT_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import contextlib  # noqa: E402

from app.integrated_app.engine_interface import RestoreEngine  # noqa: E402
from app.integrated_app.gpu_utils import (  # noqa: E402 — 设备无关 GPU 封装
    empty_gpu_cache,
    get_active_device_str,
    gpu_memory_allocated_bytes,
    gpu_memory_reserved_bytes,
    gpu_synchronize,
    is_gpu_device,
)
from app.integrated_app.optimization.gpu.memory_manager import (  # noqa: E402
    clear_memory,
    manage_model_device,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 内存守卫（可配置模式: off=关闭 / warn=告警继续 / enforce=终止）
# ---------------------------------------------------------------------------

_MEMORY_GUARD_MODE = "warn"
"""默认内存守卫模式：warn 只告警并尝试回收内存，任务继续；

enforce 为旧行为（清理+多次采样后仍超阈值则抛 MemoryError 终止任务），
off 完全不检查。对应 config.yaml ``inference.memory_guard_mode``。"""

_MEMORY_PRELOAD_MODE = "warn"
"""默认加载前内存预检模式：warn 不满足条件仅告警并继续加载；

enforce 拒绝加载（旧行为），off 跳过预检。
对应 config.yaml ``inference.memory_preload_mode``。"""

_MEMORY_THRESHOLD = 0.95
"""内存使用率阈值 (95%)，超过后按 memory_guard_mode 处理"""

_MEMORY_MIN_AVAILABLE_GB = 2.0
"""绝对可用内存下限 (GB)，低于此值同样按 memory_guard_mode 处理"""

_MEMORY_WARN_COOLDOWN_S = 30.0
"""warn 模式下同类告警的最小间隔（秒），防止逐帧检查刷爆日志"""

_MEMORY_PRELOAD_SAFETY_FACTOR = 1.5
"""加载前预检倍数：所需空闲内存 = 模型文件大小 × 该倍数"""

_VIDEO_SEGMENT_MEMORY_MODE = "warn"
"""视频分段内存守卫模式：单段估算内存 > 可用内存 × 0.5 时，

warn（默认）先把段缩到最小，仍超限则告警并继续；enforce 返回失败；
off 跳过该检查。对应 config.yaml ``inference.video_segment_memory_mode``。"""

_MEMORY_SAMPLES = 3
"""多次采样次数: enforce 模式下超阈值后连续采样 N 次取最小值，避免瞬时峰值误判"""

_MEMORY_SAMPLE_INTERVAL = 0.2
"""多次采样间隔 (秒): 每次采样之间的等待时间"""

_VALID_MEMORY_MODES = ("off", "warn", "enforce")
"""内存守卫合法模式；非法配置值回退到模块默认（warn）"""

DEFAULT_SCALING_FACTOR = 0.9152
"""VAE 潜空间默认缩放因子，来自模型配置默认值，用于归一化/反归一化潜变量"""

DEFAULT_VAE_SPATIAL_DOWNSAMPLE = 8
"""VAE 默认空间下采样因子，即像素空间到潜空间的空间分辨率缩放倍数"""

TILE_ALIGNMENT_FACTOR = 16
"""Tile 处理对齐因子，确保图像 H/W 维度是 16 的倍数，满足 VAE/DiT 下采样要求"""

TEMPORAL_ALIGN_MULTIPLE = 4
"""SeedVR2 时间维度对齐倍数: 视频帧数需满足 (T-1) 能被 4*sp_size 整除，
不足时用最后一帧填充"""

TEXT_EMBED_DIM = 5120
"""SeedVR2 文本嵌入维度，当文本嵌入文件缺失时使用零嵌入 fallback"""

DTYPE_CONVERSION_GC_INTERVAL = 50
"""dtype 转换循环中的 GC 间隔: 每转换 50 个参数执行一次垃圾回收，控制内存峰值"""

MAX_SEED = 2**32 - 1
"""最大随机种子值 (32 位无符号整数最大值)，用于生成合法的随机种子范围"""


@dataclass
class SystemMemory:
    """系统内存信息数据类，统一 psutil 和 Windows 原生 API 的返回格式

    在 Windows 上优先使用 GlobalMemoryStatusEx API（包含 Standby List），
    在其他平台使用 psutil。
    """

    total: int
    """总物理内存 (bytes)"""
    available: int
    """可用内存 (bytes)，包含 Standby List"""
    used: int
    """已用内存 (bytes)"""
    percent: float
    """使用率 (0-100)"""


def _get_system_memory() -> SystemMemory:
    """获取系统内存信息，Windows 上优先使用原生 API

    解决 psutil 在 Windows 上 available 不含 Standby List 导致 percent 偏高的问题。
    GlobalMemoryStatusEx 的 ullAvailPhys 包含 Standby List，更接近任务管理器显示值。

    Returns:
        SystemMemory: 统一格式的内存信息
    """
    if sys.platform == "win32":
        native = _get_memory_info_native()
        if native:
            native_usage, native_avail_gb = native
            # 通过可用内存反推 total（避免再次调用 API）
            total_gb = native_avail_gb / (1.0 - native_usage) if native_usage < 1.0 else native_avail_gb
            return SystemMemory(
                total=int(total_gb * 1024**3),
                available=int(native_avail_gb * 1024**3),
                used=int((total_gb - native_avail_gb) * 1024**3),
                percent=native_usage * 100.0,
            )

    # 非 Windows 或 API 失败时 fallback 到 psutil
    mem = psutil.virtual_memory()
    return SystemMemory(total=mem.total, available=mem.available, used=mem.used, percent=mem.percent)


def _get_memory_info_native() -> tuple[float, float] | None:
    """通过 Windows GlobalMemoryStatusEx 获取更准确的内存使用率和可用内存

    psutil 在 Windows 上的 available 不含 Standby List（可回收缓存页），
    导致 percent 系统性偏高。此函数直接调用 Win32 API 获取 ullAvailPhys，
    该值包含 Standby List，更接近任务管理器显示的"可用"内存。

    Returns:
        (usage_percent, available_gb) 元组，非 Windows 平台返回 None
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", wintypes.DWORD),
                ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        statex = MEMORYSTATUSEX()
        statex.dwLength = ctypes.sizeof(statex)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(statex)):
            total_gb = statex.ullTotalPhys / (1024**3)
            avail_gb = statex.ullAvailPhys / (1024**3)
            usage = 1.0 - (avail_gb / total_gb) if total_gb > 0 else 0.0
            return (usage, avail_gb)
    except Exception:
        pass
    return None


@dataclass(frozen=True)
class MemoryGuardConfig:
    """一次内存守卫检查所用的配置快照。

    每次检查都从 ``config.yaml`` 重新读取，因此改配置无需重启服务。
    """

    mode: str = _MEMORY_GUARD_MODE
    threshold: float = _MEMORY_THRESHOLD
    min_available_gb: float = _MEMORY_MIN_AVAILABLE_GB
    warn_cooldown_s: float = _MEMORY_WARN_COOLDOWN_S
    preload_mode: str = _MEMORY_PRELOAD_MODE
    preload_safety_factor: float = _MEMORY_PRELOAD_SAFETY_FACTOR
    video_segment_mode: str = _VIDEO_SEGMENT_MEMORY_MODE


def _normalize_memory_mode(value: object, default: str) -> str:
    """把配置值归一化为 off/warn/enforce；空值或非法值回退到默认。"""
    text = str(value).strip().lower() if value is not None else ""
    return text if text in _VALID_MEMORY_MODES else default


def _load_memory_config() -> MemoryGuardConfig:
    """从 config.yaml 加载内存守卫配置，读取失败时用模块默认值。

    Returns:
        MemoryGuardConfig: 模式、阈值、下限、告警节流与预检设置。
    """
    try:
        from app.integrated_app.config import get_app_config

        inf = get_app_config().inference
        return MemoryGuardConfig(
            mode=_normalize_memory_mode(getattr(inf, "memory_guard_mode", None), _MEMORY_GUARD_MODE),
            threshold=float(getattr(inf, "memory_threshold", _MEMORY_THRESHOLD)),
            min_available_gb=float(getattr(inf, "memory_min_available_gb", _MEMORY_MIN_AVAILABLE_GB)),
            warn_cooldown_s=float(getattr(inf, "memory_warn_cooldown_s", _MEMORY_WARN_COOLDOWN_S)),
            preload_mode=_normalize_memory_mode(getattr(inf, "memory_preload_mode", None), _MEMORY_PRELOAD_MODE),
            preload_safety_factor=float(getattr(inf, "memory_preload_safety_factor", _MEMORY_PRELOAD_SAFETY_FACTOR)),
            video_segment_mode=_normalize_memory_mode(
                getattr(inf, "video_segment_memory_mode", None), _VIDEO_SEGMENT_MEMORY_MODE
            ),
        )
    except Exception:
        return MemoryGuardConfig()


_memory_warn_last_at: dict[str, float] = {}


def _warn_memory_throttled(key: str, message: str, cooldown_s: float) -> bool:
    """按 key 节流输出内存告警。

    Returns:
        bool: 本次是否实际输出了日志（供调用方决定是否附带重型诊断）。
    """
    now = time.monotonic()
    interval = max(0.0, float(cooldown_s or 0.0))
    last = _memory_warn_last_at.get(key)
    if last is not None and now - last < interval:
        return False
    _memory_warn_last_at[key] = now
    logger.warning(message)
    return True


def _reclaim_memory() -> None:
    """回收可释放的内存：GPU 缓存 + Python 堆 + 进程堆。"""
    if is_gpu_device(None):
        empty_gpu_cache()
        gpu_synchronize()
    gc.collect()
    _force_release_memory()


def _log_memory_diagnostics() -> None:
    """记录详细的内存分解信息，用于超阈值时的诊断"""
    if not _HAS_PSUTIL:
        return
    try:
        mem = _get_system_memory()
        logger.warning(
            f"[内存诊断] 系统RAM: 总计={mem.total/1024**3:.1f}GB, "
            f"可用={mem.available/1024**3:.1f}GB, "
            f"已用={mem.used/1024**3:.1f}GB, "
            f"使用率={mem.percent:.1f}%"
        )

        process = psutil.Process()
        rss_gb = process.memory_info().rss / (1024**3)
        logger.warning(f"[内存诊断] 当前进程RSS: {rss_gb:.2f}GB")

        if is_gpu_device(None):
            vram_alloc = gpu_memory_allocated_bytes(None) / 1024**3
            vram_resv = gpu_memory_reserved_bytes(None) / 1024**3
            logger.warning(f"[内存诊断] GPU显存: 已分配={vram_alloc:.2f}GB, 已保留={vram_resv:.2f}GB")

        top_procs = []
        for proc in psutil.process_iter(["pid", "name", "memory_info"]):
            try:
                rss = proc.info["memory_info"].rss / (1024**3)
                top_procs.append((proc.info["name"], proc.info["pid"], rss))
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        top_procs.sort(key=lambda x: x[2], reverse=True)
        for name, pid, rss in top_procs[:5]:
            logger.warning(f"[内存诊断] Top进程: {name}(PID={pid}) RSS={rss:.2f}GB")

    except Exception as e:
        logger.debug(f"[内存诊断] 诊断信息获取失败: {e}")


def _check_memory(threshold: float | None = None, force_cleanup: bool = True, mode: str | None = None) -> float:
    """检查系统内存使用率，并按 ``memory_guard_mode`` 决定告警还是终止。

    模式（``config.yaml`` 的 ``inference.memory_guard_mode``，可用 ``mode`` 参数临时覆盖）:
    - ``off``: 不检查，直接返回当前使用率；
    - ``warn``（默认）: 超阈值时告警并尝试回收内存，**不抛出异常**，任务继续；
    - ``enforce``: 旧行为——清理并连续采样后仍超阈值则抛 ``MemoryError`` 终止任务。

    超限判定（任一满足）:
    1. 使用率 > ``memory_threshold``（默认 0.95）；
    2. 可用内存 < ``memory_min_available_gb``（默认 2.0GB）。

    Args:
        threshold: 内存使用率阈值 (0-1)，None 则从 config.yaml 读取
        force_cleanup: 超限时是否尝试回收内存
        mode: 覆盖配置的守卫模式（off/warn/enforce）

    Returns:
        本次检查得到的内存使用率 (0-1)；psutil 不可用时返回 0.0

    Raises:
        MemoryError: 仅 ``enforce`` 模式下，清理后仍超限时抛出
    """
    if not _HAS_PSUTIL:
        return 0.0

    cfg = _load_memory_config()
    if threshold is None:
        threshold = cfg.threshold
    guard_mode = _normalize_memory_mode(mode, cfg.mode) if mode is not None else cfg.mode

    mem = _get_system_memory()
    usage = mem.percent / 100.0
    available_gb = mem.available / (1024**3)

    if guard_mode == "off" or (usage <= threshold and available_gb >= cfg.min_available_gb):
        return usage

    reason = (
        f"使用率 {usage:.1%} > 阈值 {threshold:.0%}"
        if usage > threshold
        else f"可用 {available_gb:.1f}GB < 下限 {cfg.min_available_gb:.1f}GB"
    )

    if guard_mode == "warn":
        # 告警与回收都按 cooldown 节流：逐帧检查时避免每一帧都做 gc/empty_cache
        warned = _warn_memory_throttled(
            "usage",
            f"[内存守卫/warn] {reason}（可用 {available_gb:.1f}GB / "
            f"{mem.total / (1024**3):.1f}GB，任务继续；将尝试回收内存，"
            f"改为 memory_guard_mode=enforce 才会终止任务）",
            cfg.warn_cooldown_s,
        )
        if warned:
            if force_cleanup:
                _reclaim_memory()
            _log_memory_diagnostics()
        return usage

    # enforce: 旧行为（清理 -> 连续采样 -> 仍超限则终止）
    logger.warning(f"[内存] 超过阈值 ({reason})，执行清理后重试...")
    if force_cleanup:
        _reclaim_memory()

    best_usage = usage
    for i in range(_MEMORY_SAMPLES):
        time.sleep(_MEMORY_SAMPLE_INTERVAL)
        sample_mem = _get_system_memory()
        sample_usage = sample_mem.percent / 100.0

        if sample_usage < best_usage:
            best_usage = sample_usage
        logger.debug(f"[内存] 采样 {i + 1}/{_MEMORY_SAMPLES}: 使用率={sample_usage:.1%}, 最佳={best_usage:.1%}")

    final_mem = _get_system_memory()
    available_gb = final_mem.available / (1024**3)

    if best_usage > threshold or available_gb < cfg.min_available_gb:
        _log_memory_diagnostics()
        raise MemoryError(
            f"内存使用率 {best_usage:.1%} 超过阈值 {threshold:.0%}，"
            f"可用: {available_gb:.1f}GB / {final_mem.total / 1024**3:.1f}GB。"
            f"必须立即终止模型！"
        )

    logger.info(f"[内存] 清理后恢复: 使用率={best_usage:.1%}, 可用={available_gb:.1f}GB")
    return usage


def _estimate_model_size_gb(checkpoint_path: str) -> float:
    """估算模型文件大小 (GB)"""
    try:
        size_bytes = os.path.getsize(checkpoint_path)
        return size_bytes / (1024**3)
    except OSError:
        return 0.0


def _check_memory_before_load(checkpoint_path: str, label: str = "模型") -> None:
    """加载模型前的可用内存预检（模式由 ``memory_preload_mode`` 控制）。

    判定条件（任一不满足即视为预检失败）:
    1. 使用率 ≤ ``memory_threshold``；
    2. 可用内存 ≥ ``memory_min_available_gb``；
    3. 可用内存 ≥ 模型文件大小 × ``memory_preload_safety_factor``（默认 1.5，
       为 dtype 转换/反量化留余量）。

    模式:
    - ``off``: 跳过预检；
    - ``warn``（默认）: 不满足只记告警，继续加载（真实 OOM 交由运行期兜底）；
    - ``enforce``: 不满足则抛 ``MemoryError`` 拒绝加载（旧行为）。

    Args:
        checkpoint_path: 模型文件路径
        label: 模型标签 (用于日志)

    Raises:
        MemoryError: 仅 ``enforce`` 模式下不满足条件时抛出
    """
    if not _HAS_PSUTIL:
        return

    cfg = _load_memory_config()
    if cfg.preload_mode == "off":
        logger.debug(f"[内存预检] memory_preload_mode=off，跳过 {label} 预检")
        return

    model_size_gb = _estimate_model_size_gb(checkpoint_path)
    mem = _get_system_memory()
    available_gb = mem.available / (1024**3)
    usage = mem.percent / 100.0
    required_gb = model_size_gb * cfg.preload_safety_factor

    logger.info(
        f"[内存预检/{cfg.preload_mode}] {label}: 文件={model_size_gb:.2f}GB, "
        f"需要>={required_gb:.1f}GB (×{cfg.preload_safety_factor:.2f}), "
        f"可用={available_gb:.1f}GB, 当前使用率={usage:.1%}"
    )

    problems: list[str] = []
    if usage > cfg.threshold:
        problems.append(f"内存使用率 {usage:.1%} 超过阈值 {cfg.threshold:.0%}（可用 {available_gb:.1f}GB）")
    if available_gb < cfg.min_available_gb:
        problems.append(f"可用内存 {available_gb:.1f}GB 低于下限 {cfg.min_available_gb:.1f}GB")
    if available_gb < required_gb:
        problems.append(
            f"可用内存 {available_gb:.1f}GB 不足以加载 {label}（需要 {required_gb:.1f}GB，文件 {model_size_gb:.2f}GB）"
        )

    if not problems:
        return

    message = "；".join(problems)
    if cfg.preload_mode == "enforce":
        raise MemoryError(f"{message}。已拒绝加载 {label}（memory_preload_mode=enforce）")

    _warn_memory_throttled(
        f"preload:{label}",
        f"[内存预检/warn] {message}；仍继续加载 {label}"
        f"（memory_preload_mode=warn，若真实 OOM 请降分辨率或加大 blocks_to_swap）",
        cfg.warn_cooldown_s,
    )


def _log_memory(tag: str = ""):
    """记录当前内存状态 (RAM + VRAM)"""
    try:
        if _HAS_PSUTIL:
            mem = _get_system_memory()
            ram_info = f"RAM: {mem.percent:.0f}% ({mem.available/1024**3:.1f}GB可用/{mem.total/1024**3:.1f}GB)"
        else:
            ram_info = "RAM: N/A"
        vram_alloc = gpu_memory_allocated_bytes(None) / 1024**3 if is_gpu_device(None) else 0
        vram_resv = gpu_memory_reserved_bytes(None) / 1024**3 if is_gpu_device(None) else 0
        logger.info(f"[内存{tag}] {ram_info}, " f"VRAM: {vram_alloc:.2f}GB使用/{vram_resv:.2f}GB保留")
    except Exception:
        pass


def _force_release_memory():
    """强制释放 Python/PyTorch 缓存的 CPU 内存

    Python 的内存分配器不会立即将释放的内存返回给操作系统，
    导致多次推理后 RAM 累积不释放。此函数尝试强制释放缓存内存。

    Windows: 调用 msvcrt._heapmin() 返回堆内存给 OS
    Linux: 调用 malloc_trim(0) 返回内存给 OS
    """
    for _ in range(3):
        gc.collect()

    if is_gpu_device(None):
        empty_gpu_cache()
        gpu_synchronize()

    try:
        import ctypes
        import platform

        if platform.system() == "Windows":
            ctypes.CDLL("msvcrt")._heapmin()
        else:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:
        pass


def get_free_vram_gb(device: "torch.device | str | None" = None) -> float:
    """查询当前**空闲**显存 (GB)，失败时返回 0.0。

    注意：必须用空闲显存而不是总显存做容量决策。
    用总显存判断会导致「12GB 卡上已占用 6.3GB 仍按 12GB 选档」，
    进而触发 Windows WDDM 分页（表现为静默卡死而非 OOM）。
    MPS 统一内存后端以系统可用内存近似。
    """
    try:
        if device is None:
            dev_type = get_active_device_str()
            if dev_type == "mps":
                from app.integrated_app.gpu_utils import _mps_available_memory_mb

                return _mps_available_memory_mb() / 1024.0
            if dev_type == "cuda":
                free_bytes, _total_bytes = torch.cuda.mem_get_info(0)
                return free_bytes / (1024**3)
            return 0.0
        dev = torch.device(device)
        if dev.type == "mps":
            from app.integrated_app.gpu_utils import _mps_available_memory_mb

            return _mps_available_memory_mb() / 1024.0
        if dev.type == "cuda":
            idx = dev.index if dev.index is not None else 0
            free_bytes, _total_bytes = torch.cuda.mem_get_info(idx)
            return free_bytes / (1024**3)
        return 0.0
    except Exception:
        return 0.0


def offload_model_to_cpu(model, model_name: str = "Model", reason: str = "") -> bool:
    """把模型整体卸载到 CPU（保留实例，供后续任务复用）。

    与直接调用 ``model.to("cpu")`` 的区别：走 ``manage_model_device``，
    会自动处理 BlockSwap 的 ``_protect_model_from_move`` 保护
    （否则会出现 "Blocked attempt to move BlockSwap model ..." 且权重留在显存）。

    Returns:
        bool: 实际发生了卸载返回 True；模型为空/已在 CPU/失败返回 False。
    """
    if model is None:
        return False
    try:
        moved = manage_model_device(
            model,
            torch.device("cpu"),
            model_name=model_name,
            reason=reason or "freeing VRAM",
        )
    except Exception as e:  # 卸载失败不应中断推理
        logger.warning(f"{model_name} 卸载到 CPU 失败（已忽略）: {e}")
        return False

    if moved and is_gpu_device(None):
        empty_gpu_cache()
    return bool(moved)


def restore_model_to_gpu(model, device, model_name: str = "Model") -> bool:
    """把 ``offload_model_to_cpu`` 卸载的模型恢复回 GPU。

    对 BlockSwap 模型会按 ``_block_swap_config`` 重新分布 blocks 与 I/O 组件。
    """
    if model is None:
        return False
    try:
        return bool(
            manage_model_device(
                model,
                torch.device(device),
                model_name=model_name,
                reason="restoring for next task",
            )
        )
    except Exception as e:
        logger.warning(f"{model_name} 恢复到 GPU 失败（已忽略）: {e}")
        return False


def _cleanup_cuda_cache(deep: bool = True):
    """统一清理 CUDA 缓存和系统内存

    整合 clear_memory + CUDA 缓存清理 + cuBLAS workspace 清理的重复逻辑，
    防止显存碎片化导致后续推理 OOM。

    Args:
        deep: 是否执行深度内存清理（调用 clear_memory(deep=True)）
    """
    clear_memory(deep=deep, force=True)

    if hasattr(torch._C, "_cuda_clearCublasWorkspaces"):
        with contextlib.suppress(Exception):
            torch._C._cuda_clearCublasWorkspaces()

    _force_release_memory()


def _tensor_to_uint8_np(tensor: torch.Tensor) -> np.ndarray:
    """将 [-1, 1] 范围的张量转换为 [0, 255] uint8 numpy 数组

    统一视频和图像后处理中的张量转换逻辑。

    Args:
        tensor: 输入张量，值域 [-1, 1]，形状通常为 (..., C, H, W) 或 (C, H, W)

    Returns:
        np.ndarray: uint8 类型的 numpy 数组，值域 [0, 255]，通道在最后一维
    """
    return tensor.float().clamp(-1, 1).mul(0.5).add(0.5).mul(255).round().to(torch.uint8).cpu().numpy()


# ---------------------------------------------------------------------------
# 数据变换 (与官方 projects/inference_seedvr2_3b.py 一致)
# ---------------------------------------------------------------------------


class _NaResize:
    """自适应分辨率缩放变换（与官方 data.image.transforms.na_resize 对齐）

    支持两种缩放模式:
    - area: 按面积缩放，resolution 参数为目标像素面积的平方根（等比缩放）
    - 其他模式: 按长边缩放，resolution 参数为目标长边像素数

    可选仅下采样模式（downsample_only=True），当输入分辨率小于目标时不放大。
    使用双三次插值（bicubic）保证缩放质量。

    输入张量形状: T C H W（时间、通道、高度、宽度）
    输出张量形状: T C H' W'（缩放后尺寸）
    """

    def __init__(self, resolution: float, mode: str = "area", downsample_only: bool = False):
        """初始化缩放变换

        Args:
            resolution: 目标分辨率参数，语义由 mode 决定
            mode: 缩放模式，"area" 为面积缩放，其他为长边缩放
            downsample_only: 是否仅允许下采样，True 时输入小于目标不放大
        """
        self.resolution = resolution
        self.mode = mode
        self.downsample_only = downsample_only

    def __call__(self, x: torch.Tensor) -> torch.Tensor:
        """执行缩放变换

        Args:
            x: 输入张量，形状为 T C H W，值域应为 [0, 1]

        Returns:
            torch.Tensor: 缩放后的张量，形状 T C new_H new_W
        """
        t, c, h, w = x.shape
        if self.mode == "area":
            current_area = h * w
            target_area = self.resolution**2
            if self.downsample_only and current_area <= target_area:
                scale = 1.0
            else:
                scale = (target_area / current_area) ** 0.5
        else:
            scale = self.resolution / max(h, w)
            if self.downsample_only and scale >= 1.0:
                scale = 1.0

        if scale == 1.0:
            return x
        new_h, new_w = int(h * scale), int(w * scale)
        x = x.float()
        # MPS 兼容：Apple Silicon 上 bicubic 插值支持不完善（部分 torch 版本
        # 抛 "bicubic not implemented for MPS"），统一回退 CPU 计算后移回原设备
        if x.is_mps:
            x = torch.nn.functional.interpolate(
                x.reshape(1, t * c, h, w).cpu(),
                size=(new_h, new_w),
                mode="bicubic",
                align_corners=False,
            ).to("mps")
        else:
            x = torch.nn.functional.interpolate(
                x.reshape(1, t * c, h, w), size=(new_h, new_w), mode="bicubic", align_corners=False
            )
        return x.reshape(t, c, new_h, new_w)


class _DivisibleCrop:
    """整除裁剪变换，确保空间维度能被指定因子整除

    VAE 和 DiT 包含多次步长为 2 的下采样，要求输入 H/W 必须是 2^n 的倍数。
    此变换从右/下边缘裁剪多余像素，使 H/W 满足整除要求。

    输入张量形状: ... H W（任意前导维度）
    输出张量形状: ... H' W'，其中 H' % factor_h == 0, W' % factor_w == 0
    """

    def __init__(self, factor):
        """初始化整除裁剪

        Args:
            factor: 整除因子，可以是单个整数（同时应用于 H 和 W）
                   或 (h_factor, w_factor) 元组分别指定高度和宽度的因子
        """
        if not isinstance(factor, tuple):
            factor = (factor, factor)
        self.h_factor, self.w_factor = factor

    def __call__(self, x: torch.Tensor) -> torch.Tensor:
        """执行整除裁剪

        Args:
            x: 输入张量，最后两维为 H 和 W

        Returns:
            torch.Tensor: 裁剪后的张量，H/W 维度已对齐
        """
        h, w = x.shape[-2], x.shape[-1]
        new_h = h - (h % self.h_factor)
        new_w = w - (w % self.w_factor)
        if new_h != h or new_w != w:
            x = x[:, :, :new_h, :new_w]
        return x


class _RearrangeTCHW2CTHW:
    """张量维度重排变换: T C H W -> C T H W

    SeedVR2 模型内部使用 C T H W 顺序（通道在前），
    而预处理流水线输出 T C H W 顺序（时间在前），
    此变换完成维度顺序转换。
    """

    def __call__(self, x: torch.Tensor) -> torch.Tensor:
        """执行维度重排

        Args:
            x: 输入张量，形状 T C H W

        Returns:
            torch.Tensor: 重排后的张量，形状 C T H W
        """
        return rearrange(x, "t c h w -> c t h w")


# ---------------------------------------------------------------------------
# FP8 反量化
# ---------------------------------------------------------------------------


def dequantize_fp8_to_fp16(state_dict: dict) -> dict:
    """将 FP8 E4M3FN 格式的权重量化为 FP16 格式

    FP8 (E4M3FN) 是一种 8 位浮点数格式，用于减小模型文件大小和显存占用。
    推理时需要将其转换为 FP16/BF16 才能进行计算。此函数遍历 state_dict，
    将所有 FP8 张量转换为 FP16，其他张量保持不变。

    Args:
        state_dict: 模型状态字典，键为参数名，值为 torch.Tensor

    Returns:
        dict: 转换后的状态字典，FP8 张量已转为 FP16

    Note:
        这是原地转换的替代方案，返回新字典避免修改输入。
        为控制内存峰值，应配合逐个参数转换和定期 GC 使用。
    """
    new_state_dict = {}
    for key, value in state_dict.items():
        if isinstance(value, torch.Tensor) and value.dtype == torch.float8_e4m3fn:
            new_state_dict[key] = value.to(torch.float16)
        else:
            new_state_dict[key] = value
    return new_state_dict


# ---------------------------------------------------------------------------
# 图像推理配置数据类
# ---------------------------------------------------------------------------


def build_dit_load_signature(
    checkpoint_path: str,
    precision: str,
    blocks_to_swap: int,
    swap_io_components: bool,
    offload_device: str,
    attention_mode: str,
    torch_compile_args: dict | None,
) -> tuple:
    """构建 DiT 加载参数签名（成本治理 P1-2）。

    缓存的 DiT 跨任务复用前，用签名比对判断加载参数是否变化：
    变化（如 OOM 降级重试提高 blocks_to_swap、切换精度）时必须重载，
    否则复用。纯函数，便于单元测试。

    Returns:
        tuple: 可比较的加载参数签名。
    """
    return (
        str(checkpoint_path),
        str(precision),
        int(blocks_to_swap),
        bool(swap_io_components),
        str(offload_device),
        str(attention_mode),
        json.dumps(torch_compile_args or {}, sort_keys=True),
    )


class _DiTResidencyMixin:
    """DiT 驻留管理：加载签名守卫 + 按需加载 + 签名记录（图像/视频管线共用）。

    签名与加载参数同源（都取自 ``load_kwargs``），且签名记录发生在本方法内，
    而不是只写在 ``_load_dit_model`` 内部。后者让守卫依赖加载器的实现细节：
    任何替换实现（测试桩、插件化加载器）都不会回写签名，守卫于是每轮都判定
    "参数变化"并销毁重建，视频分段推理会退化成逐段重载 DiT。

    宿主类需提供：``dit`` / ``vae`` / ``device`` / ``_model_config`` /
    ``_vae_checkpoint_path`` 以及 ``_destroy_dit`` / ``_destroy_vae`` /
    ``_load_dit_model`` / ``_load_vae_model``。
    """

    dit: Any
    vae: Any
    device: str
    _model_config: dict
    _vae_checkpoint_path: str | None
    _dit_load_signature: tuple | None

    def _destroy_dit(self) -> None: ...

    def _destroy_vae(self) -> None: ...

    def _load_dit_model(self, **kwargs: Any) -> Any: ...

    def _load_vae_model(self, **kwargs: Any) -> Any: ...

    def _ensure_dit(
        self,
        *,
        load_kwargs: dict,
        force_reload: bool = False,
        release_vae: bool = False,
    ) -> bool:
        """确保 DiT 就绪，返回本次是否真正执行了加载。

        Args:
            load_kwargs: 原样透传给 ``_load_dit_model`` 的参数，同时用于推导加载签名。
            force_reload: 强制销毁缓存并按当前参数重载。
            release_vae: 加载前释放 VAE 腾内存、加载后恢复（视频分段路径需要）。
        """
        request_signature = build_dit_load_signature(
            checkpoint_path=load_kwargs.get("checkpoint_path"),
            precision=load_kwargs.get("precision", "fp16"),
            blocks_to_swap=load_kwargs.get("blocks_to_swap") or 0,
            swap_io_components=bool(load_kwargs.get("swap_io_components", False)),
            offload_device=load_kwargs.get("offload_device") or "cpu",
            attention_mode=load_kwargs.get("attention_mode") or "sdpa",
            torch_compile_args=load_kwargs.get("torch_compile_args") or None,
        )
        cached_signature = getattr(self, "_dit_load_signature", None)
        if self.dit is not None and not force_reload and cached_signature != request_signature:
            logger.info("检测到 DiT 加载参数变化，重载缓存的 DiT 模型...")
            self._destroy_dit()
            gc.collect()
            _force_release_memory()
            force_reload = True
        if self.dit is not None and not force_reload:
            return False
        if self.dit is not None:
            logger.info("force_reload_dit=True: 销毁缓存的 DiT 并按当前参数重载...")
            self._destroy_dit()
            gc.collect()
            _force_release_memory()
        logger.info("DiT 模型强制重载（force_reload_dit）..." if force_reload else "DiT 模型按需加载...")

        vae_was_loaded = bool(release_vae and self.vae is not None)
        if vae_was_loaded:
            # 内存保护: DiT 加载峰值约需 12GB RAM (6.32GB fp16 state_dict + 转换), 先释放 VAE 腾出内存
            logger.info("DiT 加载前释放 VAE 腾出内存...")
            self._destroy_vae()
            gc.collect()
            _force_release_memory()
        try:
            self.dit = self._load_dit_model(**load_kwargs)
        finally:
            # 恢复 VAE (视频阶段3 解码需要), 无论 DiT 加载成败都恢复
            if vae_was_loaded and self.vae is None:
                try:
                    logger.info("DiT 加载完成, 恢复 VAE...")
                    self.vae = self._load_vae_model(
                        model_config=self._model_config,
                        checkpoint_path=self._vae_checkpoint_path,
                        device=self.device,
                        torch_compile_args=load_kwargs.get("torch_compile_args") or None,
                    )
                    self.vae.to(device="cpu")
                except Exception as e:
                    logger.warning(f"DiT 加载后恢复 VAE 失败: {e}")
        # 记录本次成功加载的签名：下一次守卫比对以真实加载参数为准
        self._dit_load_signature = request_signature
        return True


@dataclass
class ImageInferenceConfig:
    """图像推理配置数据类，封装 DiT/VAE/推理/后处理的所有参数

    集中管理单次图像推理的完整配置，避免通过修改全局 config 字典传递参数，
    保证请求级配置隔离和线程安全。使用 from_config_dict() 从全局配置构建，
    支持通过 kwargs 覆盖特定字段。

    Attributes:
        dit_model: DiT 模型标识，格式如 "3b_fp16"
        dit_device: DiT 推理设备，如 "cuda:0"
        blocks_to_swap: BlockSwap 交换的 transformer 块数量，0 表示禁用
        swap_io_components: 是否交换 I/O 组件（输入/输出投影层）到 CPU
        dit_offload_device: DiT 卸载目标设备，通常为 "cpu"
        dit_cache_model: 是否缓存 DiT 模型（P1-2 已落地：True 时采样后跨任务保留，
            由空闲超时卸载与加载签名守卫兜底；False 时推理后销毁）
        attention_mode: 注意力实现模式，"sdpa"（PyTorch SDPA）或 "xformers"
        vae_model: VAE 模型标识
        vae_device: VAE 推理设备
        encode_tiled: 是否启用分块 VAE 编码（高分辨率必需）
        encode_tile_size: 编码块大小（像素空间）
        encode_tile_overlap: 编码块重叠像素数
        decode_tiled: 是否启用分块 VAE 解码
        decode_tile_size: 解码块大小（像素空间）
        decode_tile_overlap: 解码块重叠像素数
        tile_debug: 是否启用 tile 调试模式（输出可视化）
        vae_offload_device: VAE 卸载目标设备
        vae_cache_model: 是否缓存 VAE 模型
        seed: 随机种子，-1 表示随机生成
        resolution: 目标分辨率（长边像素）
        max_resolution: 最大分辨率上限，0 表示不限制
        batch_size: 批处理大小（当前实现为 1）
        uniform_batch_size: 是否使用统一批大小
        color_correction: 颜色校正方法，"lab"/"wavelet"/"adain"/"none"
        temporal_overlap: 时间维度重叠帧数（视频用）
        prepend_frames: 前导帧数
        input_noise_scale: 输入噪声缩放因子
        latent_noise_scale: 潜空间噪声缩放因子（蒸馏模式用）
        offload_device: 通用卸载设备
        enable_debug: 是否启用调试输出
    """

    dit_model: str = "3b_fp16"
    dit_device: str = "cuda:0"
    blocks_to_swap: int = 32
    swap_io_components: bool = True
    dit_offload_device: str = "cpu"
    dit_cache_model: bool = True
    attention_mode: str = "sdpa"
    vae_model: str = "ema_vae_fp16"
    vae_device: str = "cuda:0"
    encode_tiled: bool = True
    encode_tile_size: int = 1024
    encode_tile_overlap: int = 512
    decode_tiled: bool = True
    decode_tile_size: int = 1024
    decode_tile_overlap: int = 512
    tile_debug: str = "false"
    vae_offload_device: str = "cpu"
    vae_cache_model: bool = True
    seed: int = -1
    resolution: int = 2160
    max_resolution: int = 0
    batch_size: int = 1
    uniform_batch_size: bool = False
    color_correction: str = "lab"
    temporal_overlap: int = 0
    prepend_frames: int = 0
    input_noise_scale: float = 0.0
    latent_noise_scale: float = 0.0
    offload_device: str = "cpu"
    enable_debug: bool = False
    cache_model: bool = False
    force_reload_dit: bool = False
    output_format: str = "png"  # 输出格式："png", "jpg", "webp", "bmp", "tiff"
    torch_compile: dict = field(default_factory=dict)

    @classmethod
    def from_config_dict(cls, config: dict, **overrides) -> "ImageInferenceConfig":
        """从全局配置字典构建 ImageInferenceConfig 实例

        从 config.yaml 的 model、model.vae、inference 段读取默认值，
        并使用 overrides 参数覆盖特定字段。用于在推理入口快速构建配置。

        Args:
            config: 全局应用配置字典（通常为 app.state.config）
            **overrides: 要覆盖的字段键值对，优先级高于配置文件默认值

        Returns:
            ImageInferenceConfig: 构建好的配置实例
        """
        model_cfg = config.get("model", {})
        vae_cfg = model_cfg.get("vae", {})
        infer_cfg = config.get("inference", {})

        defaults = {
            "dit_model": f"{model_cfg.get('default_size', '3b')}_fp16",
            # BlockSwap 相关参数在 config.yaml 的 inference 段，勿从 model 段读取
            "blocks_to_swap": infer_cfg.get("blocks_to_swap", 32),
            "swap_io_components": infer_cfg.get("swap_io_components", True),
            "dit_offload_device": infer_cfg.get("offload_device", "cpu"),
            "dit_cache_model": infer_cfg.get("cache_model", True),
            "attention_mode": infer_cfg.get("attention_mode", "sdpa"),
            "encode_tiled": vae_cfg.get("encode_tiled", True),
            "encode_tile_size": vae_cfg.get("encode_tile_size", 1024),
            "encode_tile_overlap": vae_cfg.get("encode_tile_overlap", 512),
            "decode_tiled": vae_cfg.get("decode_tiled", True),
            "decode_tile_size": vae_cfg.get("decode_tile_size", 1024),
            "decode_tile_overlap": vae_cfg.get("decode_tile_overlap", 512),
            "tile_debug": vae_cfg.get("tile_debug", "false"),
            "vae_offload_device": vae_cfg.get("offload_device", "cpu"),
            "vae_cache_model": infer_cfg.get("cache_model", vae_cfg.get("cache_model", True)),
            "seed": infer_cfg.get("seed", -1),
            "resolution": infer_cfg.get("resolution", 2160),
            "max_resolution": infer_cfg.get("max_resolution", 0),
            "batch_size": infer_cfg.get("batch_size", 1),
            "uniform_batch_size": infer_cfg.get("uniform_batch_size", False),
            "color_correction": infer_cfg.get("color_correction", "lab"),
            "temporal_overlap": infer_cfg.get("temporal_overlap", 0),
            "prepend_frames": infer_cfg.get("prepend_frames", 0),
            "input_noise_scale": infer_cfg.get("input_noise_scale", 0.0),
            "latent_noise_scale": infer_cfg.get("latent_noise_scale", 0.0),
            "offload_device": infer_cfg.get("offload_device", "cpu"),
            "enable_debug": infer_cfg.get("enable_debug", False),
            "cache_model": infer_cfg.get("cache_model", False),
            "torch_compile": infer_cfg.get("torch_compile", {}),
            "output_format": infer_cfg.get("output_format", "png"),  # 输出格式配置
        }
        defaults.update(overrides)
        return cls(**defaults)


# ---------------------------------------------------------------------------
# SeedVR2 推理引擎
# ---------------------------------------------------------------------------


class SeedVR2Engine(RestoreEngine):
    """SeedVR2 视频/图像修复推理引擎 - 完整 4 阶段推理流水线实现

    继承自 RestoreEngine 抽象基类，实现 SeedVR2 模型的完整推理功能。
    采用延迟加载策略：启动时仅加载配置和文本嵌入(~1MB)，VAE/DiT 大模型
    在推理时按阶段加载，用完立即销毁，严格控制内存峰值。

    核心特性:
    - 4 阶段流水线: VAE编码 → DiT采样 → VAE解码 → 后处理
    - 分阶段模型加载/销毁: 任何时刻内存中最多一个大模型
    - BlockSwap 动态块交换: 在 GPU/CPU 间动态交换 transformer 块，降低显存需求
    - Tiled VAE: 支持分块编解码处理高分辨率输入，自动 tile size 和 OOM 回退
    - 蒸馏/标准双模式: 蒸馏模式(1步, cfg=1.0)快速推理，标准模式(50步, cfg=7.5)高质量
    - 内存安全: 95% 阈值监控、加载前预检、推理取消机制
    - 后处理增强: LAB颜色校正、小波重建、锐化、文本修复、EXIF复制

    推理模式:
    - 蒸馏模式 (distilled): cfg_scale=1.0, steps=1, 配合噪声增强实现快速推理
    - 标准模式 (standard): cfg_scale=7.5, steps=50, Euler采样 + Classifier-Free Guidance

    Args:
        config (dict): 应用配置字典，包含 model、inference、postprocessing 等段
    """
