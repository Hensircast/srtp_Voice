# Changelog

所有面向版本交付的重要变更均记录于此。版本号遵循语义化版本（Semantic Versioning）。

## [2.0.0] - 2026-12-27

**V2.0.0 全面优化与 Linux 进阶适配（首版正式 Release）**

### 1. 全仓代码复查、优化与瘦身
- 全面复查 `main.py`、`srtp_voice/` 与 `tools/` 共 32 个核心源码文件，整合 HTTP 请求/错误处理、Piper 命令构建、PCM16/WAV 读取与下混、情绪融合与参数校验及工作台公共逻辑：
  - 瘦身阶段核心源码由 **12,128 行（10,664 非空行）**精简至 **10,917 行（9,445 非空行）**，减少 **1,211 行（-9.99%）/ 1,219 非空行（-11.43%）**，零既有行为回退；
  - 拆分出 `lip_sync.generate_lip_sync_from_pcm16(...)`，消除默认流式合成阶段的二次磁盘读取。
- 复查发现并修复多处隐蔽缺陷，补齐 20 项独立回归测试（`tests/test_v200_audit_regressions.py`）：
  - 同步 VAD 预录窗口为 0 时丢失触发帧；
  - Piper `--output_file=...` 附带等号参数绕过校验及校验前删除旧 WAV；
  - 同步 LLM 响应解析失败未关闭 HTTP 响应句柄；
  - 麦克风启动失败句柄泄漏、关闭失败未通知消费线程；
  - 取消回调期间重建私有音频缓存竞态、播放器清理异常导致播放线程退出；
  - 极大整数导致情绪归一化溢出、Piper 读取线程创建失败子进程未回收、工作台输出路径改名越界与元数据指纹校验边界。

### 2. 首 Token（TTFT）与首发音字节耗时深度优化
- **TTFT 与前置链路优化**：
  - `srtp_voice/llm.py`：Ollama 流式响应由逐字节读取改为分块/低延迟读取（兼容旧测试桩），增量优化回声前缀校验；
  - 新增可选配置 `STREAM_LLM_PRECHECK_TTL_SECONDS`（默认 `0` 保持兼容，支持按 TTL 缓存已验证目录并在出错时自动失效）、`LLM_OLLAMA_KEEP_ALIVE`、`LLM_OLLAMA_THINK` 及启动期非致命 `STREAM_LLM_WARMUP`；
  - 新增 `STREAM_PARALLEL_SER`（默认 `1`）：流式麦克风模式下将轻量 `heuristic` SER 与 `asr_final` 并行重叠执行，压缩 `post_asr_setup_ms`；
  - 加速 `srtp_voice/prosody.py` 与 `srtp_voice/vad.py` 的核心 RMS / 特征提取循环（保持输出严格等价）。
- **首发音字节（First-Audio-Byte）与 TTS 播放优化**：
  - `srtp_voice/piper_session.py`：以 RIFF/WAV 块结构校验 + 自适应短轮询（2→4→8→16→20 ms）替换固定 40–60 ms 轮询睡眠与多次全量读取；
  - `srtp_voice/streaming_tts.py`：默认 `CancellableWavPlayer` 新增 `play_pcm16(...)` 内存直传低延迟流式播放，消除播放前二次磁盘解码（自定义 `player` 保持原路径契约）；
  - 新增 opt-in `TTS_PIPER_RAW_STREAM`（默认 `0`）：基于 Piper `--output_raw` 逐块直出原始 PCM16，并记录独立 `first_audio_byte` / `tts_first_byte_ms` 指标；
  - 扩展 `tools/benchmark_piper.py`（新增 `--mode micro` / `--mode raw`）与 59 项回归测试（`tests/test_v200_latency_optimizations.py`）。
- **实测微基准摘要（Windows / Python 3.12 / 离线与本机已有 Piper 公开 6 句，详见 `docs/releases/v2.0.0.md`）**：
  - Piper WAV 就绪确认：`41.773 ms → 3.195 ms`（-92.4%）；
  - 真实 Piper 常驻首句：`717.070 ms → 636.370 ms`，后五句中位数 `200.708 ms → 187.820 ms`；opt-in `--output_raw` 首句首字节 `574.492 ms`（因后续句需重加载模型，默认保持常驻关闭）；
  - HTTP 回环 TTFT（开启 30s 预检缓存）：`4.365 ms → 1.157 ms`；
  - 韵律提取：`36.995 ms → 20.523 ms`；VAD RMS（1000 次）：`18.556 ms → 8.444 ms`；并行 SER 判停至 SER 就绪（模拟 50 ms ASR）：`83.638 ms → 52.048 ms`。

### 3. Linux 平台进阶适配
- **音频设备选型与 ALSA/USB 采样率容错**：
  - 新增 `AUDIO_INPUT_DEVICE`、`AUDIO_OUTPUT_DEVICE`、`AUDIO_INPUT_SAMPLE_RATE`（支持 `auto` 或显式硬件采样率实时重采样至 16 kHz PCM16）及 CLI `--list-audio-devices`、`--input-device`、`--output-device`；未配置时保持零额外参数兼容。
- **POSIX 优雅退出与进程组隔离**：
  - `main.py` 接入 `SIGTERM` / `SIGHUP` 优雅退出信号处理（取消当前轮、保存流式指标与事件、状态机回写 `Idle`、安全回收资源）；
  - `srtp_voice/piper_session.py` 在 POSIX 下启用独立会话（`start_new_session=True`）与安全进程组回收，并支持 Linux 默认 Piper 路径自动回退探测 `PATH` / `~/.local/bin/piper` / `/usr/local/bin/piper` / `/usr/bin/piper`。
- **Linux 深度诊断与运维部署**：
  - `srtp_voice/diagnostics.py` 与 `tools/workbench_doctor.py` 新增只读脱敏 Linux 诊断（架构、`/etc/os-release`、PipeWire/PulseAudio/ALSA 声卡、共享库、`audio`/`dialout`/`uucp` 组、串口读写权限与 Piper 可执行权限）；
  - `srtp_voice/serial_out.py` 新增只读 `list_serial_ports()` 与权限提示；`srtp_voice/llm.py` 在非 Windows 下修正 Ollama 报错文案（不再提示 PowerShell）；
  - 新增 `pyproject.toml`（version `2.0.0`）、`.gitattributes`（强制 Linux 脚本 LF 行尾）、`scripts/linux/setup.sh`、`scripts/linux/run.sh`、`scripts/linux/srtp-voice.service.example`、`docs/LINUX_GUIDE.md` 与双平台回归测试 `tests/test_linux_adaptation.py`。

### 兼容性与已知限制
- V1.6 默认同步流程与 V1.8 `--streaming` 流程、串口 packet schema 与全部历史测试断言 100% 保持兼容；
- 真实 Ollama 推理、真实麦克风/扬声器听感（含老人/儿童主观自然度）与原生 Ubuntu 真机硬件运行仍需按 `docs/development/V1.8_REAL_DEVICE_TESTS.md` 和 `docs/LINUX_GUIDE.md` 在目标设备实测验收。
