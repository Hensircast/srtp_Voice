# SRTP Voice V2.0.0 Linux 平台进阶适配与部署指南

本文档面向 **Ubuntu / Debian / Raspberry Pi OS（x86_64 与 ARM64/aarch64）** 等原生 Linux 环境，说明环境部署、音频栈与设备选型、硬件采样率容错、Piper 本地配置、串口权限与 `systemd` 后台常驻运行方式。

> **验证边界说明**：本仓库 GitHub Actions CI 在 `ubuntu-latest` 上执行全量离线验证（`python -m tools.workbench validate --profile full`），覆盖所有 Linux 路径、信号、重采样、诊断、脚本语法与打包校验；但 CI 不连接真实声卡、真实麦克风或本地推理模型，真机音频与模型延迟仍须在目标 Linux 主机上按 `docs/development/V1.8_REAL_DEVICE_TESTS.md` 实测验收。

---

## 1. 一键环境检查与部署

仓库在 `scripts/linux/` 提供了纯 LF、遵循 `set -euo pipefail` 的部署与启动脚本：

```bash
# 1) 仅只读检查本机 Python、系统音频库、用户组和诊断（不写文件、不安装）
bash scripts/linux/setup.sh --check-only

# 2) 自动创建 .venv、安装基础依赖、复制 .env.example（若尚未存在）并运行诊断
bash scripts/linux/setup.sh

# 3) 按需同时安装真实 ASR（faster-whisper）和/或 SER（SenseVoice）依赖
bash scripts/linux/setup.sh --with-asr --with-ser

# 4) 如需脚本显式调用 apt 安装系统依赖（portaudio19-dev / libsndfile1 / ffmpeg）
bash scripts/linux/setup.sh --install-sys-deps
```

如需手动安装系统依赖（Debian / Ubuntu / Raspberry Pi OS）：

```bash
sudo apt update
sudo apt install python3 python3-venv portaudio19-dev libsndfile1 ffmpeg
```

使用脚本启动主程序（内置 `exec` 使 `SIGTERM` 直达 Python 进程）：

```bash
bash scripts/linux/run.sh --mode vad --streaming --continuous
```

---

## 2. 音频栈（PipeWire / PulseAudio / ALSA）与设备选择

Linux 桌面与嵌入式设备常见的“默认设备不可用 / 选错 HDMI / USB 麦克风不支持 16 kHz”问题，在 V2.0.0 中可通过以下方式直接排查与配置：

### 2.1 列出可用音频设备

```bash
python main.py --list-audio-devices
```

输出包含每个设备的索引（Index）、名称、Host API（ALSA / PulseAudio / PipeWire / JACK）、输入/输出通道数、默认采样率及当前系统默认标记；该命令在创建 `outputs/` 或加载模型前直接退出。

### 2.2 指定输入/输出设备与采样率自动重采样

可通过 `.env` 持久化或 CLI 参数临时覆盖：

```dotenv
# 支持设备整数索引或名称子串（留空则使用系统默认）
AUDIO_INPUT_DEVICE=USB
AUDIO_OUTPUT_DEVICE=0

# 留空默认直接以 SAMPLE_RATE（16000）打开；
# 设为 auto 时，若 ALSA/USB 麦克风不支持 16 kHz，将自动回退到设备默认采样率并实时重采样至 16 kHz；
# 也可显式指定硬件采样率（如 48000 或 44100）。
AUDIO_INPUT_SAMPLE_RATE=auto
```

命令行单次覆盖示例：

```bash
python main.py --mode vad --streaming --input-device "USB" --output-device 0
```

### 2.3 Headless / SSH 会话注意事项

通过 SSH 登录或无桌面会话运行若无声音，请检查：
- `XDG_RUNTIME_DIR` 是否指向当前登录用户的 `/run/user/$(id -u)`（PipeWire / PulseAudio socket 所在目录）；
- 或直接通过 `--list-audio-devices` 选用底层 ALSA 硬件设备；
- 确认当前用户属于 `audio` 组（见下文权限章节）。

---

## 3. Linux Piper 本地语音合成配置

V2.0.0 在 Linux / 非 Windows 平台上支持 **多级自动发现**：

1. 若 `.env` 显式设置了 `TTS_PIPER_EXE`，严格使用该路径（不存在时直接报错，不静默回退）；
2. 否则先查找项目内 `tools/piper/piper`；
3. 若项目内不存在，则自动回退查找 `PATH` 中的 `piper`、`~/.local/bin/piper`、`/usr/local/bin/piper`、`/usr/bin/piper`。

使用项目内二进制时请确认架构（`x86_64` 或 `aarch64`）匹配并赋予执行权限：

```bash
chmod +x tools/piper/piper
```

若系统未自带 `espeak-ng-data`，可通过 `TTS_PIPER_ESPEAK_DATA` 指向随 Piper 附带的 `espeak-ng-data` 目录。

---

## 4. 深度环境诊断与串口权限

### 4.1 深度诊断

```bash
python main.py --diagnose
python -m tools.workbench doctor
```

在 Linux 上，`--diagnose` 与 `workbench doctor` 会额外进行只读、脱敏检测：
- CPU 架构（如 `x86_64` / `aarch64`）与发行版信息（`/etc/os-release` 白名单字段）；
- 音频栈就绪状态（PipeWire、PulseAudio、ALSA 声卡数、`XDG_RUNTIME_DIR`）；
- 核心共享库（`portaudio`、`libsndfile`、`espeak-ng`）及 Piper 可执行权限；
- 当前进程所属权限组（`audio`、`dialout`、`uucp`）及 `/dev/ttyACM*`、`/dev/ttyUSB*`、`/dev/ttyAMA*` 串口节点的读写状态。

### 4.2 串口与音频组权限

如需使用底层 ALSA 设备或后续显式调用 `send_serial_packet()` 访问 `/dev/ttyACM0` / `/dev/ttyUSB0`：

```bash
sudo usermod -aG dialout,audio "$USER"
```

执行后需**重新登录**（或重启会话）权限才生效。

---

## 5. `systemd` 用户服务与 `SIGTERM` 优雅退出

V2.0.0 在 `main.py` 中接入了 POSIX `SIGTERM` / `SIGHUP` 优雅退出处理，并在 Piper 子进程管理中启用了独立会话（`start_new_session=True`）与进程组回收，避免后台停止服务时遗留孤儿进程或丢失指标：

```bash
mkdir -p ~/.config/systemd/user
cp scripts/linux/srtp-voice.service.example ~/.config/systemd/user/srtp-voice.service
# 按实际仓库路径修改 WorkingDirectory
systemctl --user daemon-reload
systemctl --user enable --now srtp-voice.service
journalctl --user -u srtp-voice.service -f
```

停止服务时（`systemctl --user stop srtp-voice.service`），`systemd` 发送 `SIGTERM`，程序会自动取消当前轮次、将状态机写回 `Idle`、保存 `outputs/streaming_metrics.json` 与 `outputs/streaming_events.json` 并安全回收所有 Piper 与 HTTP 连接资源。
