# NodePulse — notes for AI agents

NodePulse lets the user drive every CPU/GPU they own or rent (Mac, desktop PC, laptop, phone/edge, cloud GPU) from their Mac over SSH.
The goal: **the user tells an AI agent what task to run, and the agent dispatches compute safely across devices** — while the dashboard gives a clean real-time overview of GPU, CPU, and memory.

## When the user asks you to connect a machine

1. Collect host, port, user (cloud GPU boxes: usually custom port + `root`). Never ask for a password in chat.
2. `nodepulse node add <name> --host H --port P --user U [--jump N] [--env-setup "..."] --json`
   (or MCP `add_node`). In a non-interactive shell it cannot prompt; if it reports the key is not
   authorized, give the user two options:
   - paste `nodepulse key show` into the provider's SSH-key settings, then `nodepulse node test <name> --json`
   - run `nodepulse node bootstrap <name>` themselves in a terminal (asks the password once, locally)
3. Verify with `nodepulse node test <name> --json` and set `env_setup` if Python lives in conda/venv.

## Dispatching compute (GPU & CPU) & avoiding remote crashes

- Check live load first (`fleet_status` / `nodepulse status --json`).
- **GPU tasks**: `nodepulse run --node auto --sync <dir> --json -- <cmd>` (picks the least-loaded healthy NVIDIA GPU; GPUs are allowed to run up to **100%**).
- **CPU tasks**: `nodepulse run --node auto --gpus none --sync <dir> --json -- <cmd>` (picks the healthiest reachable node with low CPU load and ample free RAM).
- **Multi-GPU sweep**: `nodepulse sweep runs.txt --sync <dir> --json` (one command per line over all healthy GPUs; `{i}` = index).
- **Host crash-prevention is ON by default (`safe=True`)**:
  - Low CPU scheduling priority (`renice -n 10` on Unix, `BelowNormal` on Windows) keeps the remote desktop/OS/SSH responsive while GPU kernels still run at 100%.
  - Linux `oom_score_adj=500` ensures the OOM killer terminates only the remote job (never the OS/desktop/sshd) without breaking CUDA virtual memory.
  - Safe CPU thread headroom (`OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `TORCH_NUM_THREADS` leave cores free for the OS unless explicitly overridden via `--cpu-threads` or `max_cpu_threads`).
  - Pre-flight free-RAM guard (`min_free_ram_gb`, default 2 GB) and GPU thermal guard (`max_gpu_temp`, default 90°C) prevent stacking jobs onto a nearly-OOM or overheating machine.
- Follow & collect: `nodepulse jobs --json`, `nodepulse logs <id>`, `nodepulse pull <id> [path] --to <dir>`, `nodepulse kill <id>`.

## Slurm clusters & persistent GPU instances (integrated ResearchCompute)

- Import existing ResearchCompute config/keys/history once: `nodepulse slurm import ~/Documents/ResearchCompute` (stored under `~/.nodepulse/slurm/`, never in the repo).
- Inspect cluster availability: `nodepulse slurm cluster --json` (or MCP `slurm_cluster`).
- Request a persistent GPU/CPU instance: `nodepulse slurm create --name "..." --partition a01 --gpus 1 --cpus 32 --memory 256G --walltime 00:00:00 --json` (or MCP `slurm_create_instance`). Use `walltime="00:00:00"` for unlimited where allowed. Intent is saved before `sbatch` for idempotency; never blindly resubmit after a timeout — check `slurm_instances` first.
- Once `RUNNING` and SSH is ready, NodePulse automatically mounts the instance into `nodes.toml` (`nodepulse_node`), so its live GPU metrics appear on the home Overview page AND you can run jobs directly with `run_job(node=nodepulse_node, ...)` or get a standalone SSH command via `slurm_connection`.
- Explicitly release resources only when asked: `nodepulse slurm destroy <id>` (or MCP `slurm_destroy_instance`). Closing NodePulse never cancels Slurm allocations.

## Code map

`src/nodepulse/`: transport (SSH, wire log), probes (per-OS scripts + parsers), fleet (samplers),
jobs (detached crash-safe jobs, GPU & CPU placement, SFTP sync/pull), sweep, bootstrap (keys),
slurm (cluster parser, bound-interface login transport, instance lifecycle & inventory bridge),
server + web (overview, cluster & job dashboards), mcp_server.

## Rules for changing the code

- Stay agentless: nothing gets installed on nodes; probe logic stays as readable shell/PowerShell.
- Every remote command goes through a transport so it shows on the wire log.
- Windows probes must be PowerShell 5.1 compatible and stay under the 8191-char cmd.exe limit (a test checks it).
- State lives only in `~/.nodepulse` (or legacy `~/.rigdeck` / `NODEPULSE_HOME`). Never write IPs, keys or tokens into the repo.
- Run `uv run pytest` (includes an in-process SSH server e2e test) and `uv run ruff check src tests`.
