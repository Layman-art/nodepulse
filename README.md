# NodePulse

**Agentless SSH compute fleet & clean real-time device monitor.** From a Mac, watch the live GPU, CPU, and memory usage of every device you own or rent — over plain SSH, with nothing installed on the remote side — and let your AI agent safely dispatch GPU or CPU workloads across them.

> 一句话：在 Mac 上实时总览所有设备（电脑、服务器、边缘设备、云 GPU）的 GPU / CPU / 内存占用，并让 AI Agent 安全调用它们的算力（支持显卡跑到 100%，同时防止远端设备卡死崩溃）。远端零安装，只用 SSH。

![NodePulse: demo mode overview](docs/deck.jpg)

---

## 它能做什么

| 能力 | 命令 / 位置 |
|---|---|
| 一次性免密：输一次密码，装上专用密钥，之后全自动 | `nodepulse node add desk --host 192.168.1.20 --user me`，或总览页右上角 **+ 添加设备** |
| 接入外部算力：自定义端口、跳板机、云平台 | `nodepulse node add cloud1 --host x.com --port 41022 --user root --jump desk` |
| 简洁总览全部设备的 GPU / 显存 / CPU / 内存 / 温度 / 功耗 | `nodepulse app`（Mac 原生应用）或 `nodepulse serve --open` |
| 让 AI Agent 自动调度 GPU 或 CPU 算力 | `nodepulse mcp`（MCP server）或 CLI `--json` |
| 自动选最空闲的 GPU（可跑满 100%） | `nodepulse run --sync . -- python train.py` |
| 自动选最空闲的 CPU 节点跑纯 CPU 任务 | `nodepulse run --gpus none --sync . -- python preprocess.py` |
| 批量实验铺满多卡（一卡一任务，空出来就补位） | `nodepulse sweep runs.txt --sync .` |
| 把结果 / checkpoint 拉回 Mac | `nodepulse pull <job> outputs` |
| 接入新类型的算力（Slurm、Docker、K8s、云厂商 API…） | `providers.py` 注册表 + `nodepulse.providers` 插件入口 |

## 防崩溃保护机制（显卡可跑满 100%，主机不卡死）

调用其他个人电脑或服务器跑任务时，NodePulse 默认开启主机级防崩溃保护，同时**绝不限制显卡性能（GPU 可放心跑到 100%）**：

- **低 CPU 调度优先级**：Unix 自动 `renice -n 10`（+ Linux `ionice` 低 I/O 优先级），Windows 通过 `Win32_ProcessStartup` 以 `BelowNormal` 优先级启动，保证目标电脑的桌面、系统和 SSH 始终流畅响应，且不影响 CUDA 显卡满载计算。
- **防 OOM 崩溃保护**：Linux 自动设置 `oom_score_adj=500`（兼容 CUDA，不使用会破坏 CUDA 的 `ulimit -v`），内存告急时只终止远端任务进程而不会拖垮整机；派发前也会自动检查主机剩余内存（默认至少保留 `2 GB` 余量）。
- **CPU 线程余量保护**：自动为 `OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `TORCH_NUM_THREADS` 预留系统核心余量（默认约 75% 且至少预留 2 个核心，可通过 `nodepulse node set <name> max_cpu_threads=...` 或 `--cpu-threads` 自定义）。
- **过热保护**：自动调度会跳过温度超过 `90°C`（可调 `max_gpu_temp`）的显卡，避免过热宕机。

## 设计原则：透明

- **远端零安装（agentless）**。采集靠一段可读的 shell / PowerShell 循环，通过 SSH 流式返回原始数据，所有计算都在 Mac 端完成。`nodepulse probe show linux|windows|darwin` 可随时查看完整脚本。
- **通信日志抽屉**。点击右上角 `>_` 图标可按需查看 NodePulse 发出的每一条 SSH 命令、耗时和退出码。
- **所有状态在一个目录**：`~/.nodepulse/`（自动兼容旧版 `~/.rigdeck/` 中的密钥、节点清单与任务记录，无需重新配对）。不碰你的 `~/.ssh`。
- **任务在节点上透明可见**：`~/.nodepulse/jobs/<id>/` 里就是 `run.sh`（或 `run.cmd`）、`log`、`exit`。
- 依赖极少：`asyncssh`、`fastapi`、`uvicorn`。前端为纯 HTML/CSS/JS，无构建步骤，无外部 CDN。

## 安装

需要 Python ≥ 3.11（推荐用 [uv](https://docs.astral.sh/uv/)）。

### Mac 应用（推荐）

```bash
git clone https://github.com/Layman-art/nodepulse.git && cd nodepulse
./scripts/install-macos-app.sh
```

装好后：

- **应用程序里多一个 NodePulse**（启动台 / Spotlight 搜 `NodePulse`）。双击打开就是简洁总览窗口，关掉窗口或 ⌘Q 即退出；远端节点上正在跑的任务不受影响。
- 终端里多一个 `nodepulse` 命令（`~/.local/bin/nodepulse`），`nodepulse init` 生成专用密钥。
- `git pull` 之后重新跑一次脚本即可更新。
- 需要 [uv](https://docs.astral.sh/uv/) 和 Xcode Command Line Tools（`xcode-select --install`）。

### 只用命令行 / 开发

```bash
uv sync --extra app --extra mcp
uv run nodepulse init     # 初始化目录与专用 ed25519 密钥
uv run nodepulse app      # 原生窗口；或 nodepulse serve --open 用浏览器
```

## 快速上手

```bash
# 1) 加机器（提示输入一次密码安装公钥，密码不落盘）
nodepulse node add desk   --host 192.168.1.20 --user me   --tag rtx5070
nodepulse node add laptop --host 192.168.1.31 --user me   --tag rtx4060

# 2) 查看各设备状态
nodepulse status

# 3) 打开总览界面
nodepulse serve --open                # http://127.0.0.1:7310

# 4) 派发 GPU 或 CPU 任务（通常直接让 AI Agent 帮你调用）
cd ~/Documents/my-project
nodepulse run --sync . -f -- python train.py --epochs 10         # 自动选最空闲 GPU
nodepulse run --gpus none --sync . -- python preprocess.py       # 自动选最空闲 CPU 节点
nodepulse pull 1ba60528 outputs                                  # 拉回结果 → ./nodepulse-results/1ba60528/outputs
```

每台机器的环境激活与安全参数写一次即可：

```bash
nodepulse node set desk env_setup="conda activate torch"
nodepulse node set desk min_free_ram_gb=4 max_cpu_threads=18
```

## 让 AI Agent 帮你调度算力

```bash
claude mcp add nodepulse -- ~/Documents/nodepulse/.venv/bin/nodepulse mcp
```

之后直接告诉 AI Agent：「帮我把这个训练脚本放到现在最空闲的显卡上跑」或「把这个 CPU 预处理任务丢到负载最低的电脑上跑」。Agent 会先调 `fleet_status`，再通过 `run_job`（默认开启防崩溃保护）安全派发，你可以在 NodePulse 的「运行任务」页实时查看日志，或一键停止。约定见 [CLAUDE.md](CLAUDE.md)。

## 节点准备

详见 [docs/SETUP.md](docs/SETUP.md)（支持 Linux / WSL2 / Windows 原生 OpenSSH / macOS / 云 GPU / Tailscale 组网）。

## 安全模型

- 仪表盘只监听 `127.0.0.1`；校验 `Host` 头（防 DNS rebinding）；所有写操作要求页面内注入的随机 token；WebSocket 校验 Origin。
- 主机密钥首次连接时固定（TOFU）。之后若密钥变化，NodePulse 会拒绝连接并提示。
- 密码只在终端 `node add` / `node bootstrap` 时输入一次，用完即丢。网页和 AI Agent 永远拿不到密码。

## 开发与测试

```bash
uv sync --extra mcp
uv run pytest
uv run ruff check src tests
uv run nodepulse serve --demo
```

MIT License.
