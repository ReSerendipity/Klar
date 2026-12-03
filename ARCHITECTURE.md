# 架构 — SeedVR2-Turbo

> 治理定位：`delivery=release`、`lifecycle=active`（`governance/desired-state.json`）。
> 本文按 2026-11-29 的实际目录结构生成；数据流与边界须由维护者在实现变更时同步复核。

## 1. 定位

**基于 SeedVR2 扩散模型的视频与图像超分辨率修复工具箱 —— 独立运行、一键修复，无需 ComfyUI。**

## 2. 组件与依赖方向

```text
应用层：app/ (173)、desktop/ (99)、website/ (19)
服务层：portable_launcher/ (4)、launcher/ (2)
工具层：scripts/ (74)
资产层：model_lib/ (50)、model/ (1)
测试层：tests/ (201)、perf/ (9)
支撑层：docs/ (59)、.github/ (34)
其他层：common/ (27)、.githooks/ (10)、demo/ (10)、deploy/ (7)、data/ (6)、training/ (5)、experiments/ (2)、configs_3b/ (1)、configs_7b/ (1)、logs/ (1)
根级层：根级文件 (29)
```

| 组件 | 目录 | 文件数 | 代表文件 |
|---|---|---|---|
| `tests` | `tests/` | 201 | `tests/__init__.py`, `tests/capture-screenshots.js`, `tests/check-responsive.js` |
| `app` | `app/` | 173 | `app/__init__.py`, `app/clean_launch.py`, `app/integrated_app/__init__.py` |
| `desktop` | `desktop/` | 99 | `desktop/README.md`, `desktop/package-lock.json`, `desktop/package.json` |
| `scripts` | `scripts/` | 74 | `scripts/_ui_verify_server.py`, `scripts/agent_cli.py`, `scripts/audit_api_consistency.py` |
| `docs` | `docs/` | 59 | `docs/AI应用分发安全加固指南.md`, `docs/CODING_STANDARDS.md`, `docs/COMPLIANCE_CHECKLIST.md` |
| `model_lib` | `model_lib/` | 50 | `model_lib/SOURCE.md`, `model_lib/__init__.py`, `model_lib/common/__init__.py` |
| `common` | `common/` | 27 | `common/__init__.py`, `common/cache.py`, `common/config.py` |
| 根级文件 | `/` | 29 | `.dockerignore`, `.editorconfig`, `.env.example` |
| `website` | `website/` | 19 | `website/docs/.vitepress/config.mts`, `website/docs/guide/api.md`, `website/docs/guide/architecture.md` |
| `.githooks` | `.githooks/` | 10 | `.githooks/README.md`, `.githooks/commit-msg`, `.githooks/install.sh` |
| `demo` | `demo/` | 10 | `demo/README.md`, `demo/assets/inputs/input-1.jpg`, `demo/assets/inputs/input-2.jpg` |
| `perf` | `perf/` | 9 | `perf/__init__.py`, `perf/benchmark/__init__.py`, `perf/benchmark/bench_restore_api.py` |
| `deploy` | `deploy/` | 7 | `deploy/kubernetes/deployment.yaml`, `deploy/kubernetes/pdb.yaml`, `deploy/kubernetes/pvc-data.yaml` |
| `data` | `data/` | 6 | `data/test/image/transforms/area_resize.py`, `data/test/image/transforms/divisible_crop.py`, `data/test/image/transforms/na_resize.py` |
| `training` | `training/` | 5 | `training/__init__.py`, `training/dataset_manifest.py`, `training/distributed_trainer.py` |
| `portable_launcher` | `portable_launcher/` | 4 | `portable_launcher/README.md`, `portable_launcher/launcher.ps1`, `portable_launcher/launcher.sh` |
| `experiments` | `experiments/` | 2 | `experiments/_diag_ab.py`, `experiments/_diag_vae_bench.py` |
| `launcher` | `launcher/` | 2 | `launcher/release-notes-portable.md`, `launcher/requirements-small.txt` |
| `configs_3b` | `configs_3b/` | 1 | `configs_3b/config.json` |
| `configs_7b` | `configs_7b/` | 1 | `configs_7b/config.json` |
| `logs` | `logs/` | 1 | `logs/.gitkeep` |
| `model` | `model/` | 1 | `model/.gitkeep` |

依赖方向：入口层（应用 / 页面）调用领域层（业务模块），领域层依赖基础设施层（脚本、配置、模型资产）；反向引用不允许。

## 3. 数据流

上传视频 / 图像 → 推理管线修复 → 编码输出；`website/` 与 `portable_launcher/` 为分发面。

## 4. 外部依赖

| 依赖 | 用途 | 不可用时 |
|---|---|---|
| Python 依赖 | 推理管线 | 无法修复 |
| CUDA 运行时 | GPU 加速 | 退化为 CPU 或不可用 |

## 5. 边界与非目标

- 发布链只走 §10：远端优先、tag 驱动、资产附 `SHA256SUMS.txt`。
- 分发产物由 CI 生成，不入库。
- 不入库：密钥 / token / 口令 / 连接串、本机绝对路径、`local/` 与 `AGENTS.md`、构建产物。
- 治理正文只在 `ReSerendipity/.github/governance`，本仓不复制规则正文。

## 6. 变更影响面

| 改什么 | 必须同步 | 由谁校验 |
|---|---|---|
| 目录结构 / 入口 | 本文「组件与依赖方向」与「数据流」 | 维护者 |
| CI 与门禁 | 本仓 `README.md` 的测试命令；治理仓 §20 远端载体口径 | `audit-drift.py` |
| 依赖清单 | 锁文件与 `.github/dependabot.yml` 的生态段 | Dependabot / `lock-consistency` |
| README 展示图 | §8.1 真实性红线（图必须来自真实运行） | 治理仓 `readme-image-provenance` |

## 7. Pipeline 阶段与关键参数

主推理入口是 `app/integrated_app/engines/seedvr2_engine.py`，视频流式实现位于
`app/integrated_app/engines/_video_pipeline.py`。一次视频修复按以下阶段推进：

| 阶段 | 入口 / Owner | 输入 → 输出 | 关键参数 |
|---|---|---|---|
| 0. 提交与预检 | `routes/restore/upload.py`、`services/restore_service.py::vram_preflight_gate` | 上传文件 → 任务 / 历史记录 | `task_type`、`dit_model`、`resolution`、`max_resolution`、`blocks_to_swap`、磁盘水位 |
| 1. 模型配置与完整性 | `model_manager.py::load_model`、`engines/seedvr2_engine.py::load_model` | 本地权重 → 可推理引擎 | `model_size`、`precision`、SHA256 白名单、设备 |
| 2. 视频分段 | `_video_pipeline.py::_choose_segment_size`、`compute_temporal_segments` | 视频元数据 → 段边界 | `batch_size` / `temporal_segment_size`、`temporal_overlap`、可用 RAM |
| 3. VAE 编码 | `_vae_pipeline.py::_vae_encode` | 像素段 → latent | `encode_tiled`、`encode_tile_size`、`encode_tile_overlap` |
| 4. DiT 采样 | `_dit_pipeline.py::_generation_step` | latent → 修复 latent | `inference_mode`、`sample_steps`、`cfg_scale`、`seed`、`blocks_to_swap` |
| 5. VAE 解码 | `_vae_pipeline.py::_vae_decode` | 修复 latent → 像素段 | `decode_tiled`、`decode_tile_size`、`decode_tile_overlap` |
| 6. 后处理与写帧 | `_video_pipeline.py` 主循环、`color_fix.py`、`security/watermark.py` | 像素段 → PNG 帧序列 | `color_correction`、`segment_overlap_weight`、水印策略 |
| 7. 视频合成 | `video_processor.py::FFmpegWrapper.compose_video` | PNG 帧 + 源音轨 → MP4 | `fps`、CRF、容器 comment |
| 8. 落账与清理 | `history_db.py`、`services/output_retention.py` | 结果 → 历史 / 保留策略 | `processing_time`、`vram_peak_mb`、`retention.*` |

参数默认值的权威来源是 `config.yaml` 与 `config_models.py`；请求字段见
`VideoRestoreParams`。`resolution` 表示目标短边，`max_resolution` 表示长边上限；
`batch_size` 在视频链路中同时决定段大小，需满足 `4n+1` 对齐。

## 8. 目录职责树

```text
SeedVR2-Turbo/
├── app/
│   ├── clean_launch.py                 # 启动入口：环境隔离、GPU/FFmpeg 预检
│   └── integrated_app/
│       ├── app_server.py               # FastAPI 组装、lifespan、路由发现
│       ├── routes/                     # HTTP 适配：restore/system/ui/downloads
│       ├── services/                   # 任务编排、重试、断点、保留策略
│       ├── engines/                    # SeedVR2 推理实现与 pipeline mixins
│       ├── optimization/               # BlockSwap、VAE tile、时序融合、扩展引擎
│       ├── security/                   # PathGuard、完整性、水印、审计
│       ├── middleware/                 # CSRF、限流、安全头、错误处理
│       ├── templates/ static/ locales/# Web UI 与五语文案
│       └── config.py config_models.py  # 配置加载与 Pydantic 契约
├── common/                             # 扩散采样、分布式、通用工具
├── model_lib/                          # vendored DiT/VideoVAE 架构（禁区）
├── configs_3b/ configs_7b/             # 模型架构 JSON
├── model/                              # 本地权重（不提交）
├── data/                               # 上传、历史 DB、checkpoint
├── outputs/                            # 修复成品与任务级临时帧目录
├── tests/                              # pytest、Playwright、GPU 冒烟
├── perf/benchmark/                     # API 性能与质量基线工具
├── scripts/                            # 下载、诊断、打包、完整性工具
├── desktop/                            # Tauri v2 桌面壳
├── deploy/                             # Kubernetes 清单
├── docs/ website/                      # 开发文档与 VitePress 站点
└── .github/workflows/                  # CI、GPU smoke、发布与容器流水线
```

## 9. 硬件门槛与耗时基线

### 9.1 配置门槛

| 模型 / 精度 | 最低显存 | 说明 |
|---|---:|---|
| SeedVR2-3B FP8 | 8 GB | 当前唯一真正的低驻留档；FP8 仅权重存储格式，推理仍按 FP16/FP32 |
| SeedVR2-3B FP16 | 16 GB | 量化格式 `mxfp8/int8_convrot/nvfp4` 加载期反量化，按同档计入 |
| SeedVR2-7B FP8 | 12 GB | 7B 低驻留档 |
| SeedVR2-7B / 7B-Sharp FP16 | 24 GB | 高分辨率建议同时开启 BlockSwap 与 VAE tiling |

其他最低条件：Python 3.12+、NVIDIA CUDA GPU、FFmpeg；源码开发建议 16 GB 以上 RAM，
磁盘三档：安装包约 0.4 GB；安装后不含模型约 3 GB；含 3B 模型约 25 GB（建议预留 ≥30 GB，另计输出文件）。门槛值来自 `config.yaml` 的
`model.models.<size>.min_vram_*_gb`，不是性能承诺。

### 9.2 耗时口径与复现

性能对比必须固定硬件、输入、模型精度、分辨率、帧数、种子、BlockSwap 与 VAE tile；
跳过首次 `torch.compile` 编译后至少跑两次，取稳态值。视频核心指标是
`processing_time / output_frames`，不要用上传等待或轮询间隔代替推理耗时。

```bash
python perf/benchmark/bench_restore_api.py \
  --file <10s-video.mp4> --label video_baseline \
  --task-type video --dit-model 3b_fp8 --resolution 128 \
  --param blocks_to_swap=8 --param batch_size=5 --no-archive
```

### 9.3 本机实测基线（2026-11-28）

单机单次实测，不是 SLA：Windows 11、Intel 32 逻辑核、31.7 GB RAM、NVIDIA RTX 5070 Ti
Laptop GPU（11.9 GB 可见显存）、驱动 621.40、Python 3.12.10、PyTorch 2.13.0+cu132。
模型为本地现有 SeedVR2-3B FP8，未下载权重。

| 场景 | 输入 / 参数 | 结果 |
|---|---|---|
| 图像冒烟 | 128×128，1 步蒸馏，BlockSwap=8 | 38.419 s，VRAM peak 4367.3 MiB，输出存在 |
| 视频全量基线 | 10.000 s，128×128，12 fps，120 帧，24 段，BlockSwap=8 | 56.634 s，2.119 fps，输出 10.000 s / 120 帧 |
| 视频中断后续跑 | 同上；第 2 段前注入中断，保留首段 5 帧后恢复 | 续跑 68.249 s，复用 1/24 段，输出 10.000 s / 120 帧 |

说明：续跑含模型重载与状态校验，且只跳过 1 段，因此总耗时高于全量基线是预期现象；
本次只验证正确性，不把单次结果外推为性能提升。视频元数据中的 `vram_peak_mb` 为 0，
表示本轮未采到有效峰值，不能作为显存基线。128×128 小图超出当前水印载荷容量，产物按
`mark_metadata` 策略降级并生成 provenance sidecar；该限制不影响视频时长/帧数断言。

## 10. 构建、运行与测试命令

```bash
# 源码安装（Windows 推荐 install.bat；跨平台开发者可用 uv）
install.bat
uv sync

# 启动 Web 服务（默认 127.0.0.1:7870，端口占用自动顺延）
python -X utf8 app/clean_launch.py

# 定向测试
python -X utf8 -m pytest tests/test_frame_resume.py tests/test_video_pipeline.py tests/test_video_resume_wiring.py -q

# 全量测试与覆盖率（fail_under=55）
python -X utf8 -m pytest tests/ --cov=app/integrated_app --cov-fail-under=55 -q

# 静态检查与结构守卫
ruff check . && black --check . && mypy app/integrated_app
python .github/scripts/check_layout.py
python scripts/check_spec_refs.py

# 桌面壳
cd desktop && npm install && npm run tauri dev
cd desktop/src-tauri && cargo test && cargo clippy --all-targets -- -D warnings

# 容器
docker compose up -d --build
```
