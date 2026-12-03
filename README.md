<div align="center">

<img src="assets/icon.svg" width="112" alt="NodePulse 图标" />

# NodePulse

**在 Mac 上实时总览所有设备的 GPU / CPU / 内存，并让 AI Agent 安全地调用它们的算力。**

远端零安装，只用 SSH。

<sub>Agentless SSH compute fleet for Mac: watch every device's GPU, CPU and memory in real time, and let your AI agent dispatch workloads across them without freezing the host.</sub>

[![Release](https://img.shields.io/github/v/release/Layman-art/nodepulse?color=3794ff)](https://github.com/Layman-art/nodepulse/releases)
[![License](https://img.shields.io/github/license/Layman-art/nodepulse?color=3794ff)](LICENSE)
![Python](https://img.shields.io/badge/Python-3.11+-3776ab?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-macOS-1f2328?logo=apple&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-ready-8b5cf6)

[快速上手](#快速上手) · [功能一览](#功能一览) · [让 AI Agent 调度算力](#让-ai-agent-调度算力) · [防崩溃保护](#防崩溃保护) · [节点准备](docs/SETUP.md)

<img src="docs/screenshots/overview.webp" width="100%" alt="NodePulse 设备总览：四台设备的 GPU、显存、CPU、内存、温度与功耗（演示模式）" />

<sub>截图来自演示模式（<code>nodepulse serve --demo</code>），数据为合成数据。</sub>

</div>

## 为什么做 NodePulse

手里的算力往往是散的：一台带独显的台式机、一台游戏本、实验室的服务器、临时租的云 GPU，也许还有一个 Slurm 集群。想知道哪张卡空着，得一台台 `ssh` 上去敲 `nvidia-smi`；想让 AI Agent 帮忙跑实验，又怕它把别人正在用的电脑卡死。

NodePulse 把这些设备收进一个窗口：

- **看得全**。每台设备的 GPU 占用、显存、CPU、内存、温度、功耗每秒刷新，谁在忙、谁空着一眼可见。
- **用得上**。一条命令把任务派到最空闲的 GPU 或 CPU 节点，代码自动同步过去，结果自动拉回来。也可以直接交给 AI Agent 调度。
- **不添乱**。远端什么都不用装。任务默认带主机防崩溃保护：显卡可以跑满 100%，但对方的桌面、系统和 SSH 始终流畅。

## 快速上手

### 1. 安装

需要 Python ≥ 3.11 和 [uv](https://docs.astral.sh/uv/)。

**Mac 应用（推荐）**

```bash
git clone https://github.com/Layman-art/nodepulse.git && cd nodepulse
./scripts/install-macos-app.sh
```

装好后，应用程序里会多一个 **NodePulse**（启动台或 Spotlight 搜索即可），终端里多一个 `nodepulse` 命令。关掉窗口或按 ⌘Q 即退出，远端正在跑的任务不受影响。更新时 `git pull` 后重新运行一次脚本。脚本还需要 Xcode Command Line Tools（`xcode-select --install`）。

**只用命令行**

```bash
uv sync --extra app --extra mcp
uv run nodepulse init          # 初始化 ~/.nodepulse 与专用 ed25519 密钥
uv run nodepulse app           # 原生窗口；或 nodepulse serve --open 用浏览器
```

还没有接入设备？`nodepulse serve --demo --open` 可以先用合成数据预览界面。

### 2. 添加设备

```bash
# 输一次密码安装专用公钥，之后全自动免密；密码不落盘
nodepulse node add desk   --host 192.168.1.20 --user me --tag rtx5070
nodepulse node add laptop --host 192.168.1.31 --user me --tag rtx4060

# 云 GPU：自定义端口，需要时走跳板机
nodepulse node add cloud1 --host connect.example.com --port 41022 \
    --user root --jump desk
```

也可以在总览页右上角点 **+ 添加设备**。每台机器的环境激活命令和安全参数只需写一次：

```bash
nodepulse node set desk env_setup="conda activate torch"
nodepulse node set desk min_free_ram_gb=4 max_cpu_threads=18
```

### 3. 查看与派发

```bash
nodepulse status          # 各设备 CPU / GPU / 内存快照
nodepulse app             # 打开总览界面

cd ~/Documents/my-project

# 自动选最空闲的 GPU；--sync 先把当前目录同步过去，-f 跟随日志
nodepulse run --sync . -f -- python train.py --epochs 10

# 纯 CPU 任务：自动选最空闲的 CPU 节点
nodepulse run --gpus none --sync . -- python preprocess.py

# 把结果拉回 ./nodepulse-results/<任务 ID>/
nodepulse pull 1ba60528 outputs
```

## 功能一览

| 能力 | 命令 / 位置 |
|---|---|
| 一次性免密：输一次密码装上专用密钥，之后全自动 | `nodepulse node add <名字> --host <IP> --user <用户>` |
| 接入外部算力：自定义端口、跳板机、云平台 | `--port 41022 --jump <节点名>` |
| 总览全部设备的 GPU / 显存 / CPU / 内存 / 温度 / 功耗 | `nodepulse app` 或 `nodepulse serve --open` |
| 自动选最空闲的 GPU 跑任务 | `nodepulse run --sync . -- python train.py` |
| 自动选最空闲的 CPU 节点跑纯 CPU 任务 | `nodepulse run --gpus none --sync . -- python prep.py` |
| 批量实验铺满多卡：一卡一任务，空出来就补位 | `nodepulse sweep runs.txt --sync .` |
| 查看日志、停止任务、拉回结果与 checkpoint | `nodepulse logs` · `nodepulse kill` · `nodepulse pull` |
| 让 AI Agent 调度算力 | `nodepulse mcp`（MCP server），或 CLI 加 `--json` |
| 查看 Slurm 集群余量、申请持久 GPU 实例 | 「集群算力」页，或 `nodepulse slurm ...` |
| 接入新类型的算力（Docker、K8s、云厂商 API） | `providers.py` 注册表与 `nodepulse.providers` 插件入口 |

<div align="center">
<img src="docs/screenshots/detail.webp" width="100%" alt="设备详情：近 5 分钟负载趋势、每张 GPU 的显存、温度、功耗与进程，以及 CPU 各核心占用" />
<sub>点开任意设备：近 5 分钟负载趋势、每张 GPU 的显存 / 温度 / 功耗 / 进程、CPU 各核心占用。</sub>
</div>

## 让 AI Agent 调度算力

把 NodePulse 注册为 MCP server（以 Claude Code 为例）：

```bash
claude mcp add nodepulse -- ~/.local/bin/nodepulse mcp
```

<sub>从源码运行时，把路径换成 <code>&lt;仓库目录&gt;/.venv/bin/nodepulse</code>（需先 <code>uv sync --extra mcp</code>）。</sub>

之后直接用自然语言下任务：

> 帮我把这个训练脚本放到现在最空闲的显卡上跑。<br/>
> 把这个 CPU 预处理任务丢到负载最低的电脑上。

Agent 会先调用 `fleet_status` 查看实时负载，再通过 `run_job` 派发（默认开启防崩溃保护）。你可以在「运行任务」页实时看日志，或一键停止。

| MCP 工具 | 用途 |
|---|---|
| `fleet_status` · `list_nodes` | 查看各设备的实时负载与清单 |
| `run_job` · `list_jobs` · `job_status` · `job_log` · `kill_job` | 派发、跟踪、停止任务 |
| `pull_results` | 把结果拉回 Mac |
| `add_node` · `test_node` · `remove_node` · `public_key` | 管理设备（Agent 永远拿不到密码） |
| `slurm_cluster` · `slurm_create_instance` · `slurm_instances` · `slurm_destroy_instance` 等 | 查看集群余量、申请与释放 Slurm 实例 |

给 Agent 的完整使用约定见 [CLAUDE.md](CLAUDE.md)。

## Slurm 集群

除了自己的机器，NodePulse 也能管理 Slurm 集群上的持久 GPU / CPU 实例。在「集群算力」页配置登录节点后：

```bash
nodepulse slurm cluster            # 各分区与节点的 GPU / CPU 余量
nodepulse slurm ls                 # 实例列表
nodepulse slurm destroy <实例 ID>  # 显式释放（scancel）

# 申请一个持久实例
nodepulse slurm create --name "exp-a" --partition <分区> \
    --gpus 1 --cpus 32 --memory 256G
```

实例进入运行状态并打通 SSH 后，会自动挂载到「设备总览」，和普通设备一样展示实时指标、接收任务。关闭 NodePulse 不会取消 Slurm 分配，只有显式 `destroy` 才会释放。

## 防崩溃保护

把任务派到别人的电脑或共用服务器上时，最怕把整机拖垮。NodePulse 默认开启主机级保护，同时**不限制显卡性能**：

| 保护 | 做法 | 效果 |
|---|---|---|
| 低调度优先级 | Unix 下 `renice -n 10`（Linux 另加 `ionice`）；Windows 以 `BelowNormal` 优先级启动 | 桌面、系统和 SSH 保持流畅，CUDA 满载计算不受影响 |
| 防 OOM | Linux 设置 `oom_score_adj=500`；派发前检查剩余内存（默认至少留 2 GB） | 内存告急时只终止任务进程，不拖垮整机 |
| CPU 线程余量 | 自动设置 `OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `TORCH_NUM_THREADS`（约 75% 核心，至少留 2 核） | 系统始终有核心可用 |
| 过热保护 | 自动调度跳过超过 90°C 的显卡 | 避免过热宕机 |

阈值都可以按设备调整：`nodepulse node set <名字> max_cpu_threads=16 min_free_ram_gb=4 max_gpu_temp=85`，或在单次任务上用 `--cpu-threads`。确实需要时，`--unsafe` 关闭保护，`--force` 跳过派发前检查。

> 防 OOM 用的是 `oom_score_adj` 而不是 `ulimit -v`，因为后者会破坏 CUDA 的虚拟内存映射。

## 设计原则：透明

- **远端零安装（agentless）**。采集靠一段可读的 shell / PowerShell 循环，通过 SSH 流式返回原始数据，所有计算都在 Mac 端完成。`nodepulse probe show linux|windows|darwin` 可随时查看完整脚本。
- **每条命令都看得见**。点右上角 `>_` 打开通信日志，NodePulse 发出的每一条 SSH 命令、耗时和退出码都在里面。
- **状态只在一个目录**：`~/.nodepulse/`。不碰你的 `~/.ssh`，也不往仓库里写 IP、密钥或 token。（旧版 `~/.rigdeck/` 中的密钥、节点清单与任务记录会自动沿用，无需重新配对。）
- **任务在节点上一目了然**：`~/.nodepulse/jobs/<id>/` 里就是 `run.sh`（或 `run.cmd`）、`log` 和 `exit`。
- **依赖极少**：`asyncssh`、`fastapi`、`uvicorn`。前端是纯 HTML / CSS / JS，无构建步骤，无外部 CDN。

## 支持的节点

节点只需要满足一个条件：**能 SSH 登录**。

| 节点 | 说明 |
|---|---|
| Linux | 装好 `openssh-server` 即可 |
| Windows 原生 | 系统自带的 OpenSSH Server，探针兼容 PowerShell 5.1 |
| Windows + WSL2 | 直接 SSH 进 WSL，`nvidia-smi` 由 Windows 驱动透传 |
| macOS | 支持 Apple Silicon GPU 占用 |
| Android（Termux） | 免 root，展示芯片、内存与 CPU 占用，可跑轻量 CPU 任务 |
| 云 GPU | 自定义端口、跳板机、平台公钥登录 |
| Slurm 集群 | 持久实例自动挂载为设备 |

各环境的配置步骤、Tailscale 异地组网和排错方法见 [docs/SETUP.md](docs/SETUP.md)。

## 安全模型

- 仪表盘只监听 `127.0.0.1`，校验 `Host` 头（防 DNS rebinding）；所有写操作要求页面内注入的随机 token；WebSocket 校验 Origin。
- 主机密钥首次连接时固定（TOFU）。之后若密钥变化，NodePulse 会拒绝连接并提示。
- 密码只在终端执行 `node add` / `node bootstrap` 时输入一次，用完即丢。网页和 AI Agent 永远拿不到密码。

## 开发与测试

```bash
uv sync --extra mcp
uv run pytest                    # 含进程内 SSH 服务器的端到端测试
uv run ruff check src tests
uv run nodepulse serve --demo    # 用合成数据预览界面
```

## License

[MIT](LICENSE)
