# rigdeck

**Agentless SSH compute fleet for one person's machines.** From a Mac, drive the CPUs and GPUs of every box you own or rent — over plain SSH, with nothing installed on the remote side — and monitor them on a clean, real-time overview dashboard.

> 一句话：在 Mac 上统一调用自己所有电脑（以及租来的云 GPU）的 CPU / GPU。远端零安装，只用 SSH；每一条发出去的命令都看得见。

![deck: demo mode with synthetic nodes](docs/deck.jpg)

---

## 它能做什么

| 能力 | 命令 / 位置 |
|---|---|
| 一次性免密：输一次密码，装上专用密钥，之后全自动 | `rigdeck node add desk --host 192.168.1.20 --user me`，或仪表盘右上角的 **+ 添加设备** |
| 接入外部算力：自定义端口、跳板机、云平台 | `rigdeck node add cloud1 --host x.com --port 41022 --user root --jump desk` |
| 实时看全部机器的 CPU / 每核 / 内存 / GPU 利用率 / 显存 / 温度 / 功耗 | `rigdeck serve --open`（仪表盘），`rigdeck status`（终端） |
| 把任务派到最空闲的 GPU（跨机器自动选卡） | `rigdeck run --sync . -- python train.py` |
| 把一批实验铺满所有 GPU（一卡一任务，空出来就补位） | `rigdeck sweep runs.txt --sync .` |
| 把结果 / checkpoint 拉回 Mac | `rigdeck pull <job> outputs` |
| 让 Claude 帮你接入新服务器、派任务 | `rigdeck mcp`（MCP server）或直接调 CLI `--json` |
| 接入新类型的算力（Slurm、Docker、K8s、云厂商 API…） | `providers.py` 注册表 + `rigdeck.providers` 插件入口，见下文 |

**它不做的事**：不会把 4060 + 5070 + M1 Pro "合并成一块大 GPU"。机器之间只有网络，显卡架构也不同。rigdeck 做的是*调度*：把任务送到合适的机器上跑，再把结果拿回来。这也是 Slurm / Ray 的本质。

## 设计原则：透明

- **远端零安装（agentless）**。采集靠一段可读的 shell / PowerShell 循环，通过 SSH 流式返回原始数据，所有计算（CPU 差分、网速、内存口径）都在 Mac 端完成。`rigdeck probe show linux|windows|darwin` 打印的就是会在节点上跑的完整脚本。
- **通信日志抽屉**。点击右上角 `>_` 图标可随时查看 rigdeck 发出的每一条 SSH 命令、耗时和退出码。
- **所有状态在一个目录**：`~/.rigdeck/`（节点清单 TOML、专用密钥、known_hosts、任务账本 SQLite）。不碰你的 `~/.ssh`。
- **任务在节点上也是透明的**：`~/.rigdeck/jobs/<id>/` 里就是 `run.sh`（或 `run.cmd`）、`log`、`exit`，可以直接 SSH 上去看。
- 依赖很少：`asyncssh`、`fastapi`、`uvicorn`。前端是纯 HTML/CSS/JS，没有构建步骤，没有 CDN。

## 安装

需要 Python ≥ 3.11（推荐用 [uv](https://docs.astral.sh/uv/)）。

### Mac 应用（推荐）

```bash
git clone https://github.com/Layman-art/rigdeck.git && cd rigdeck
./scripts/install-macos-app.sh
```

装好后：

- **应用程序里多一个 rigdeck**（启动台 / Spotlight 搜 `rigdeck`）。双击打开就是仪表盘窗口，关掉窗口或 ⌘Q 即退出；节点上正在跑的任务不受影响。
- 终端里多一个 `rigdeck` 命令（`~/.local/bin/rigdeck`），`rigdeck init` 生成专用密钥。
- `git pull` 之后重新跑一次脚本即可更新。脚本做的事写在它的开头注释里：`uv tool install` 本仓库，再生成 `rigdeck.app`（Info.plist、图标、一个几行的 C 启动器 `scripts/launcher.c`，本地 ad-hoc 签名，因为 macOS 不允许把 shell 脚本直接当作应用的主程序）。
- 需要 [uv](https://docs.astral.sh/uv/) 和 Xcode Command Line Tools（`xcode-select --install`）。

### 只用命令行 / 开发

```bash
uv sync --extra app --extra mcp
uv run rigdeck init     # 建 ~/.rigdeck、生成专用 ed25519 密钥
uv run rigdeck app      # 原生窗口；或 rigdeck serve --open 用浏览器
```

## 快速上手

```bash
# 1) 加机器（会提示输入一次密码，用来安装公钥；密码不落盘）
rigdeck node add desk   --host 192.168.1.20 --user me   --tag rtx5070
rigdeck node add laptop --host 192.168.1.31 --user me   --tag rtx4060

# 2) 看看都通了没
rigdeck status

# 3) 仪表盘
rigdeck serve --open                # http://127.0.0.1:7310

# 4) 在 Mac 的项目目录里，直接把训练派出去
cd ~/Documents/my-project
rigdeck run --sync . -f -- python train.py --epochs 10      # 自动选最空闲的 GPU，-f 实时看日志
rigdeck run --node desk --gpus 0 --sync . -- python train.py # 指定机器和卡

# 5) 一批实验铺满所有卡
cat > runs.txt <<'EOF'
python train.py --lr 1e-3 --seed {i}
python train.py --lr 3e-4 --seed {i}
python train.py --lr 1e-4 --seed {i}
EOF
rigdeck sweep runs.txt --sync .      # 加 --use-mac 把 Mac 的 MPS 也算一个槽位

# 6) 拿结果
rigdeck jobs
rigdeck pull 1ba60528 outputs         # → ./rigdeck-results/1ba60528/outputs
```

每台机器的环境激活写一次即可：

```bash
rigdeck node set desk env_setup="conda activate torch"
rigdeck node set cloud1 env_setup="source /root/miniconda3/bin/activate"
```

## 节点准备

- **Linux / WSL2**：`sudo apt install openssh-server`。WSL2 里直接起 sshd 需要端口转发或 mirrored 网络，见 [docs/SETUP.md](docs/SETUP.md)。
- **Windows 原生**：启用系统自带的 OpenSSH Server，见 [docs/SETUP.md](docs/SETUP.md)。管理员账户的 `administrators_authorized_keys` 及其 ACL（中文系统也适用）由 rigdeck 自动处理。
- **云 GPU 平台**：通常给 `ssh -p 端口 root@域名` + 密码。直接 `rigdeck node add`，或把 `rigdeck key show` 的公钥贴进平台的 SSH 密钥设置。
- 不在同一个局域网？用 [Tailscale](https://tailscale.com) 之类的组网工具，把 IP 换成 tailnet 地址即可。
- 本机开着 Clash 等代理的 TUN / 全局模式时，确认局域网网段走直连，否则 SSH 可能超时。

## 安全模型

- 仪表盘只监听 `127.0.0.1`；校验 `Host` 头（防 DNS rebinding）；所有写操作要求页面内注入的随机 token（`~/.rigdeck/token`）；WebSocket 校验 Origin。
- 主机密钥首次连接时固定（等价 OpenSSH 的 `accept-new`）。之后如果密钥变化，rigdeck 会拒绝连接并提示，不会静默接受。
- 密码只在 `node add` / `node bootstrap` 时在你的终端里输入一次，用完即丢。MCP / Claude 永远拿不到密码。

## 让 Claude 帮你接服务器

```bash
claude mcp add rigdeck -- ~/Documents/rigdeck/.venv/bin/rigdeck mcp
```

之后可以直接说：「把 region-7.example.com 端口 41022 的 4090 机器接进来，用户 root」。Claude 调 `add_node`，如果公钥还没授权，会把公钥和下一步告诉你。工具列表：`list_nodes`、`fleet_status`、`add_node`、`test_node`、`remove_node`、`public_key`、`run_job`、`list_jobs`、`job_status`、`job_log`、`kill_job`、`pull_results`。不想用 MCP 的话，所有 CLI 命令都支持 `--json`，Claude Code 也能直接调用。约定见 [CLAUDE.md](CLAUDE.md)。

## 扩展：接入新类型的算力

每个节点有一个 `kind`（写在 `nodes.toml` 里），由它选择 **provider**。provider 把节点变成一个 transport，只需实现 4 个方法：`run`、`stream`、`put_file`、`close`（有 SFTP 的话再加 `connection`，即可支持代码同步和结果回传）。监控、任务、sweep、仪表盘、MCP 对所有 kind 通用。

- 内置：`local`（本机）、`ssh`（Linux / WSL2 / Windows / macOS / 云 GPU 主机）
- 预留：`slurm`（集群登录节点，`sbatch`/`squeue`）、`docker`、`kubernetes`、`cloud`（按需开关机的云实例）
- 插件：在你自己的包里声明 `[project.entry-points."rigdeck.providers"]`，调用 `register(kind, factory)` 即可，无需改 rigdeck 源码。完整契约写在 [`src/rigdeck/providers.py`](src/rigdeck/providers.py) 的文件头注释里。

HTTP 接口（仪表盘和外部工具共用，需 token）：`GET/POST /api/nodes`、`DELETE /api/nodes/{name}`、`GET /api/providers`、`GET/POST /api/jobs`、`GET /api/jobs/{id}/log`、`POST /api/jobs/{id}/kill`、`GET /api/state`、`WS /ws`。在终端里 `rigdeck node add` 或手改 `nodes.toml`，仪表盘会在 2 秒内自动出现新节点。

## 架构

```
Mac (controller)
 ├─ rigdeck CLI ─┐
 ├─ MCP server ──┼─ JobRunner ── Pool (one asyncssh connection per node, ProxyJump) ──ssh──▶ nodes
 └─ deck server ─┘     │                                                      ▲
      │                └─ ~/.rigdeck/jobs.db                                   │ probe loop (sh / PowerShell)
      └─ Fleet: per-node sampler ── FrameAssembler ── MetricsComputer ◀────────┘ framed raw text, 1 Hz
            └─ WebSocket ──▶ browser deck (vanilla JS, canvas scopes)
```

| 文件 | 内容 |
|---|---|
| `transport.py` | 本地 / SSH 传输、主机密钥固定、Wire 日志、PowerShell `-EncodedCommand` 封装 |
| `probes.py` | 三个平台的采集脚本与解析（`/proc`、`vm_stat`/`ioreg`、CIM 原始计数器、`nvidia-smi`） |
| `fleet.py` | 每节点一个采样协程，断线指数退避重连 |
| `jobs.py` | 分离式任务（unix `set -m; nohup`；Windows `Win32_Process.Create` 脱离 sshd job object）、GPU 选择、SFTP 增量同步、结果回传 |
| `sweep.py` | 多 GPU 扇出调度 |
| `bootstrap.py` | 密钥生成与安装（含 Windows 管理员密钥 ACL） |
| `providers.py` | 算力类型注册表与插件入口 |
| `server.py` / `web/` | 仪表盘与 HTTP API |
| `desktop.py` | 原生窗口（`rigdeck app` / rigdeck.app） |
| `mcp_server.py` | MCP 工具 |

## 开发

```bash
uv sync --extra mcp
uv run pytest            # 含一个进程内真实 SSH server 的端到端测试：免密引导、采集、同步、任务、sweep、回传
uv run ruff check src tests
uv run rigdeck serve --demo   # 用合成节点预览仪表盘
```

## Roadmap

- 持久化任务队列（关掉终端也继续派发 sweep）
- `slurm` / `docker` / `cloud` provider
- 多卡 / 多机分布式训练的启动辅助（torchrun 参数生成）
- Slurm 集群作为一种节点类型

MIT License.
