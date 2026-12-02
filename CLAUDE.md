# rigdeck — notes for Claude

rigdeck lets the user (a PhD researcher) drive every CPU/GPU they own or rent from their Mac over SSH.
The goal: **compute is called from the Mac**: monitoring supports that, it is not the point.

## When the user asks you to connect a machine

1. Collect host, port, user (cloud GPU boxes: usually custom port + `root`). Never ask for a password in chat.
2. `rigdeck node add <name> --host H --port P --user U [--jump N] [--env-setup "..."] --json`
   (or MCP `add_node`). In a non-interactive shell it cannot prompt; if it reports the key is not
   authorized, give the user two options:
   - paste `rigdeck key show` into the provider's SSH-key settings, then `rigdeck node test <name> --json`
   - run `rigdeck node bootstrap <name>` themselves in a terminal (asks the password once, locally)
3. Verify with `rigdeck node test <name> --json` and set `env_setup` if Python lives in conda/venv.

## Dispatching compute

- `rigdeck run --node auto --sync <dir> --json -- <cmd>`: least-loaded NVIDIA GPU fleet-wide
- `rigdeck sweep runs.txt --sync <dir> --json`: one command per line over all GPUs (`{i}` = index)
- `rigdeck jobs --json`, `rigdeck logs <id>`, `rigdeck pull <id> [path] --to <dir>`

## Code map

`src/rigdeck/`: transport (SSH, wire log), probes (per-OS scripts + parsers), fleet (samplers),
jobs (detached jobs, GPU pick, SFTP sync/pull), sweep, bootstrap (keys), server + web (deck), mcp_server.

## Rules for changing the code

- Stay agentless: nothing gets installed on nodes; probe logic stays as readable shell/PowerShell.
- Every remote command goes through a transport so it shows on the wire log.
- Windows probes must be PowerShell 5.1 compatible and stay under the 8191-char cmd.exe limit (a test checks it).
- State lives only in `~/.rigdeck` (`RIGDECK_HOME`). Never write IPs, keys or tokens into the repo.
- Run `uv run pytest` (includes an in-process SSH server e2e test) and `uv run ruff check src tests`.
