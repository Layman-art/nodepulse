"""Agentless probes: one plain shell / PowerShell loop per node, streamed over SSH.

The remote side runs a readable script that prints framed sections once per interval:

    @@NODEPULSE BEGIN <unix-ts>
    @@cpu
    cpu  4705 356 584 3699176 23060 0 277 0 0 0
    ...
    @@gpu
    0, GPU-..., NVIDIA GeForce RTX 5070, 37, 12, 2301, 12227, 48, 81.3, 250.0, 30, 2655, 3090, P2
    @@NODEPULSE END

All arithmetic (CPU deltas, network rates, memory accounting) happens HERE on the
controller, so the remote script stays dumb and auditable. `nodepulse probe show <os>`
prints exactly what will run on a node.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from nodepulse.transport import powershell

PROBE_VERSION = 1

NV_FIELDS = [
    "index", "uuid", "name", "utilization.gpu", "utilization.memory", "memory.used", "memory.total",
    "temperature.gpu", "power.draw", "power.limit", "fan.speed", "clocks.sm", "clocks.max.sm", "pstate",
]  # fmt: skip
NV_QUERY = f"nvidia-smi --query-gpu={','.join(NV_FIELDS)} --format=csv,noheader,nounits"
NV_APPS = (
    "nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits"
)
NV_FACTS = "nvidia-smi --query-gpu=index,name,memory.total,driver_version --format=csv,noheader,nounits"

MIB = 1024 * 1024


# ═════════════════════════════════════════════════════════════ scripts
def _linux_probe(interval: float) -> str:
    return f"""export LC_ALL=C
NV=0; command -v nvidia-smi >/dev/null 2>&1 && NV=1
STAT=0; [ -r /proc/stat ] && STAT=1
NC=$(nproc 2>/dev/null || echo 1)
while :; do
  echo "@@NODEPULSE BEGIN $(date +%s)"
  if [ $STAT = 1 ]; then
    echo "@@cpu"; grep '^cpu' /proc/stat 2>/dev/null
  else
    echo "@@acpu"; ps -eo pcpu 2>/dev/null | awk -v n="$NC" 'NR>1{{s+=$1}} END{{printf "%.1f\\n", (n>0?s/n:s)}}'
  fi
  echo "@@mem"; grep -E '^(MemTotal|MemAvailable|SwapTotal|SwapFree):' /proc/meminfo 2>/dev/null
  echo "@@load"; cat /proc/loadavg 2>/dev/null || uptime 2>/dev/null | sed -n 's/.*load average: *//p'
  echo "@@net"; tail -n +3 /proc/net/dev 2>/dev/null
  if [ $NV = 1 ]; then
    echo "@@gpu"; {NV_QUERY} 2>&1
    echo "@@gpuproc"; {NV_APPS} 2>/dev/null
  fi
  echo "@@NODEPULSE END" || exit 0
  sleep {interval:g}
done"""


def _darwin_probe(interval: float) -> str:
    # `top -l 2 -s N` reports CPU over the last N seconds and doubles as the loop clock.
    return f"""export LC_ALL=C
while :; do
  T=$(top -l 2 -s {max(1, round(interval))} -n 0 | grep -E '^(CPU usage|Load Avg)' | tail -2)
  echo "@@NODEPULSE BEGIN $(date +%s)"
  echo "@@mtop"; echo "$T"
  echo "@@vmstat"; vm_stat
  echo "@@mmem"; sysctl -n hw.memsize
  echo "@@swap"; sysctl -n vm.swapusage
  echo "@@agpu"; ioreg -r -d 1 -w 0 -c IOAccelerator | grep -oE '"(Device Utilization %|In use system memory)"=[0-9]+'
  echo "@@mnet"; netstat -ibn | grep '<Link#' | grep -v '^lo'
  echo "@@NODEPULSE END" || exit 0
done"""


def _windows_probe_ps(interval: float) -> str:
    ms = int(interval * 1000)
    return f"""$ErrorActionPreference='SilentlyContinue'
try{{[Console]::OutputEncoding=[Text.Encoding]::UTF8}}catch{{}}
$nv=Get-Command nvidia-smi -ErrorAction SilentlyContinue
$cs=New-CimSession
$w=[Console]::Out
while($true){{
 $sw=[Diagnostics.Stopwatch]::StartNew()
 $b=New-Object Text.StringBuilder
 [void]$b.AppendLine('@@NODEPULSE BEGIN '+[DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
 [void]$b.AppendLine('@@wcpu')
 foreach($p in (Get-CimInstance -CimSession $cs Win32_PerfRawData_PerfOS_Processor)){{[void]$b.AppendLine($p.Name+'|'+$p.PercentProcessorTime+'|'+$p.Timestamp_Sys100NS)}}
 $o=Get-CimInstance -CimSession $cs Win32_OperatingSystem
 [void]$b.AppendLine('@@wmem')
 [void]$b.AppendLine(''+$o.TotalVisibleMemorySize+'|'+$o.FreePhysicalMemory)
 [void]$b.AppendLine('@@wnet')
 foreach($n in (Get-CimInstance -CimSession $cs Win32_PerfRawData_Tcpip_NetworkInterface)){{[void]$b.AppendLine($n.Name+'|'+$n.BytesReceivedPersec+'|'+$n.BytesSentPersec)}}
 if($nv){{
  [void]$b.AppendLine('@@gpu')
  foreach($l in (& nvidia-smi --query-gpu={",".join(NV_FIELDS)} --format=csv,noheader,nounits)){{[void]$b.AppendLine($l)}}
  [void]$b.AppendLine('@@gpuproc')
  foreach($l in (& nvidia-smi --query-compute-apps=gpu_uuid,pid,process_name,used_memory --format=csv,noheader,nounits)){{[void]$b.AppendLine($l)}}
 }}
 [void]$b.AppendLine('@@NODEPULSE END')
 try{{$w.Write($b.ToString());$w.Flush()}}catch{{exit}}
 $left={ms}-$sw.ElapsedMilliseconds
 if($left -gt 0){{Start-Sleep -Milliseconds $left}}
}}"""


def _linux_facts() -> str:
    return f"""export LC_ALL=C
HN=$(hostname 2>/dev/null)
if command -v getprop >/dev/null 2>&1; then
  MKT=$(getprop ro.product.marketname 2>/dev/null)
  [ -z "$MKT" ] && MKT=$(getprop ro.product.model 2>/dev/null)
  [ -z "$HN" ] || [ "$HN" = "localhost" ] && [ -n "$MKT" ] && HN="$MKT"
  AV=$(getprop ro.build.version.release 2>/dev/null)
  OS_STR="Android ${{AV:-Linux}}${{MKT:+ ($MKT)}}"
else
  . /etc/os-release 2>/dev/null
  OS_STR="${{PRETTY_NAME:-Linux}} ($(uname -r))"
fi
CPU=$(grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^ *//')
[ -z "$CPU" ] && command -v getprop >/dev/null 2>&1 && CPU=$(getprop ro.soc.model 2>/dev/null)
[ -z "$CPU" ] && CPU=$(grep -m1 -E '^(Hardware|Processor)' /proc/cpuinfo 2>/dev/null | cut -d: -f2- | sed 's/^ *//')
[ -z "$CPU" ] && CPU=$(uname -m)
echo "hostname=${{HN:-linux}}"
echo "os=$OS_STR"
echo "cpu=$CPU"
echo "threads=$(nproc 2>/dev/null || echo 1)"
echo "cores=$(lscpu -p=core,socket 2>/dev/null | grep -v '^#' | sort -u | wc -l)"
echo "mem_kb=$(awk '/^MemTotal:/{{print $2}}' /proc/meminfo 2>/dev/null)"
grep -qi microsoft /proc/version 2>/dev/null && echo "wsl=1"
command -v nvidia-smi >/dev/null 2>&1 && {NV_FACTS} 2>/dev/null | sed 's/, /|/g; s/^/gpu=/'
true"""


def _darwin_facts() -> str:
    return """export LC_ALL=C
echo "hostname=$(hostname -s)"
echo "os=macOS $(sw_vers -productVersion)"
echo "cpu=$(sysctl -n machdep.cpu.brand_string)"
echo "threads=$(sysctl -n hw.ncpu)"
echo "cores=$(sysctl -n hw.physicalcpu)"
echo "pcores=$(sysctl -n hw.perflevel0.logicalcpu 2>/dev/null)"
echo "ecores=$(sysctl -n hw.perflevel1.logicalcpu 2>/dev/null)"
echo "mem_kb=$(( $(sysctl -n hw.memsize) / 1024 ))"
echo "agpu_cores=$(ioreg -rc IOAccelerator -d 1 | grep -oE '"gpu-core-count" = [0-9]+' | grep -oE '[0-9]+$' | head -1)"
true"""


def _windows_facts_ps() -> str:
    return f"""$ErrorActionPreference='SilentlyContinue'
try{{[Console]::OutputEncoding=[Text.Encoding]::UTF8}}catch{{}}
$c=Get-CimInstance Win32_Processor | Select-Object -First 1
$o=Get-CimInstance Win32_OperatingSystem
$t=(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfLogicalProcessors -Sum).Sum
$k=(Get-CimInstance Win32_Processor | Measure-Object -Property NumberOfCores -Sum).Sum
"hostname=$env:COMPUTERNAME"
"os=$($o.Caption) $($o.Version)"
"cpu=$($c.Name.Trim())"
"threads=$t"
"cores=$k"
"mem_kb=$($o.TotalVisibleMemorySize)"
$adm=([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$grp=(whoami /groups) -match 'S-1-5-32-544'
"admin=$([int]($adm -or [bool]$grp))"
if(Get-Command nvidia-smi -ErrorAction SilentlyContinue){{ & {NV_FACTS} | ForEach-Object {{ 'gpu=' + ($_ -replace ', ','|') }} }}"""


def probe_script(os_name: str, interval: float = 1.0) -> str:
    """Human-readable probe source (what `nodepulse probe show` prints)."""
    return {"linux": _linux_probe, "darwin": _darwin_probe, "windows": _windows_probe_ps}[os_name](interval)


def probe_command(os_name: str, interval: float = 1.0) -> str:
    script = probe_script(os_name, interval)
    if os_name == "windows":
        return powershell(script, f"probe:windows v{PROBE_VERSION}")
    return f"sh -c {_sq(script)}"


def facts_command(os_name: str) -> str:
    if os_name == "windows":
        return powershell(_windows_facts_ps(), "facts:windows")
    return f"sh -c {_sq(_linux_facts() if os_name == 'linux' else _darwin_facts())}"


def _sq(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


# ═════════════════════════════════════════════════════════════ parsing helpers
def _num(s: str | None) -> float | None:
    if s is None:
        return None
    s = s.strip().strip("[]")
    if not s or s.upper() in ("N/A", "NOT SUPPORTED", "UNKNOWN", "ERR!"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_facts(text: str) -> dict:
    facts: dict = {"gpus": []}
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k, v = k.strip(), v.strip()
        if k == "gpu":
            p = v.split("|")
            if len(p) >= 3:
                facts["gpus"].append(
                    {
                        "index": int(_num(p[0]) or 0),
                        "name": p[1].strip(),
                        "mem_total": int((_num(p[2]) or 0) * MIB),
                        "driver": p[3].strip() if len(p) > 3 else "",
                    }
                )
        elif k in ("threads", "cores", "pcores", "ecores", "agpu_cores", "admin", "wsl"):
            n = _num(v)
            if n is not None:
                facts[k] = int(n)
        elif k == "mem_kb":
            n = _num(v)
            if n:
                facts["mem_total"] = int(n * 1024)
        else:
            facts[k] = v
    return facts


@dataclass
class Frame:
    ts: int
    sections: dict[str, list[str]] = field(default_factory=dict)


class FrameAssembler:
    """Feed lines, get complete frames. Tolerates garbage between frames (banners, MOTD)."""

    def __init__(self):
        self._cur: Frame | None = None
        self._sec: str | None = None

    def feed(self, line: str) -> Frame | None:
        if line.startswith(("@@NODEPULSE BEGIN", "@@RIGDECK BEGIN")):
            ts = _num(line.split()[-1])
            self._cur, self._sec = Frame(int(ts or 0)), None
            return None
        if self._cur is None:
            return None
        if line.startswith(("@@NODEPULSE END", "@@RIGDECK END")):
            done, self._cur = self._cur, None
            return done
        if line.startswith("@@"):
            self._sec = line[2:].strip()
            self._cur.sections.setdefault(self._sec, [])
        elif self._sec is not None and line.strip():
            self._cur.sections[self._sec].append(line)
        return None


def parse_nvidia(lines: list[str], procs: list[str] | None = None) -> list[dict]:
    gpus = []
    for line in lines:
        p = [x.strip() for x in line.split(", ")]
        if len(p) < len(NV_FIELDS) or _num(p[0]) is None:
            continue  # error text from nvidia-smi (driver hiccup) — skip, don't crash
        g = dict(zip(NV_FIELDS, p, strict=False))
        gpus.append(
            {
                "index": int(_num(g["index"]) or 0),
                "uuid": g["uuid"],
                "name": g["name"],
                "util": _num(g["utilization.gpu"]),
                "mem_util": _num(g["utilization.memory"]),
                "mem_used": int((_num(g["memory.used"]) or 0) * MIB),
                "mem_total": int((_num(g["memory.total"]) or 0) * MIB),
                "temp": _num(g["temperature.gpu"]),
                "power": _num(g["power.draw"]),
                "power_limit": _num(g["power.limit"]),
                "fan": _num(g["fan.speed"]),
                "clock": _num(g["clocks.sm"]),
                "clock_max": _num(g["clocks.max.sm"]),
                "pstate": g["pstate"],
                "procs": [],
            }
        )
    by_uuid = {g["uuid"]: g for g in gpus}
    for line in procs or []:
        p = [x.strip() for x in line.split(", ")]
        if len(p) >= 4 and p[0] in by_uuid:
            mem = _num(p[3])
            by_uuid[p[0]]["procs"].append(
                {"pid": int(_num(p[1]) or 0), "name": p[2].replace("\\", "/").rsplit("/", 1)[-1],
                 "mem": int(mem * MIB) if mem is not None else None}
            )  # fmt: skip
    return gpus


_VIRTUAL_NIC = re.compile(
    r"^(lo|docker|veth|br-|virbr|vmnet|utun|awdl|llw|bridge|anpi|ap\d|gif|stf|tailscale|zt)"
)


# ═════════════════════════════════════════════════════════════ metrics
class MetricsComputer:
    """Stateful: turns consecutive frames into rates/percentages for one node."""

    def __init__(self, os_name: str, agpu_name: str = "Apple GPU"):
        self.os = os_name
        self.agpu_name = agpu_name
        self._cpu_prev: dict[str, tuple[float, float]] = {}
        self._net_prev: tuple[float, float, float] | None = None

    def compute(self, frame: Frame, now: float) -> dict:
        s = frame.sections
        snap: dict = {
            "t": frame.ts or int(now),
            "cpu": None,
            "mem": None,
            "gpus": [],
            "net": None,
            "load": None,
        }
        if self.os == "linux":
            snap["cpu"] = self._linux_cpu(s.get("cpu", []))
            if snap["cpu"] is None and s.get("acpu"):
                v = _num(s["acpu"][0])
                if v is not None:
                    snap["cpu"] = {"total": max(0.0, min(100.0, v)), "cores": []}
            snap["mem"] = self._linux_mem(s.get("mem", []))
            load_tokens = (s.get("load") or [""])[0].replace(",", " ").split()
            load_nums = [_num(x) for x in load_tokens[:3]]
            snap["load"] = (
                load_nums if len(load_nums) == 3 and all(v is not None for v in load_nums) else None
            )
            snap["net"] = self._rate(self._linux_net(s.get("net", [])), now)
        elif self.os == "darwin":
            snap["cpu"], snap["load"] = self._darwin_top(s.get("mtop", []))
            snap["mem"] = self._darwin_mem(s.get("vmstat", []), s.get("mmem", []), s.get("swap", []))
            snap["net"] = self._rate(self._darwin_net(s.get("mnet", [])), now)
            ag = self._apple_gpu(s.get("agpu", []))
            if ag:
                snap["gpus"].append(ag)
        elif self.os == "windows":
            snap["cpu"] = self._windows_cpu(s.get("wcpu", []))
            snap["mem"] = self._windows_mem(s.get("wmem", []))
            snap["net"] = self._rate(self._windows_net(s.get("wnet", [])), now)
        if "gpu" in s:
            snap["gpus"] = parse_nvidia(s["gpu"], s.get("gpuproc"))
        return snap

    # ── linux
    def _linux_cpu(self, lines: list[str]) -> dict | None:
        total, cores = None, []
        for line in lines:
            p = line.split()
            if len(p) < 5 or not p[0].startswith("cpu"):
                continue
            v = [float(x) for x in p[1:9]] + [0.0] * (8 - len(p[1:9]))
            idle = v[3] + v[4]  # idle + iowait
            tot = sum(v[:8])
            pct = self._delta_pct(p[0], tot - idle, tot)
            if p[0] == "cpu":
                total = pct
            else:
                cores.append(pct)
        if total is None:
            return None
        return {"total": total, "cores": [c if c is not None else 0.0 for c in cores]}

    def _delta_pct(self, key: str, busy: float, tot: float) -> float | None:
        prev = self._cpu_prev.get(key)
        self._cpu_prev[key] = (busy, tot)
        if prev is None or tot <= prev[1]:
            return None
        return max(0.0, min(100.0, 100.0 * (busy - prev[0]) / (tot - prev[1])))

    @staticmethod
    def _linux_mem(lines: list[str]) -> dict | None:
        kv = {}
        for line in lines:
            k, _, rest = line.partition(":")
            n = _num(rest.split()[0]) if rest.split() else None
            if n is not None:
                kv[k] = n * 1024
        if "MemTotal" not in kv:
            return None
        total = kv["MemTotal"]
        used = total - kv.get("MemAvailable", 0)
        st, sf = kv.get("SwapTotal", 0), kv.get("SwapFree", 0)
        return {"total": int(total), "used": int(used), "swap_total": int(st), "swap_used": int(st - sf)}

    @staticmethod
    def _linux_net(lines: list[str]) -> tuple[float, float] | None:
        rx = tx = 0.0
        seen = False
        for line in lines:
            if ":" not in line:
                continue
            name, _, rest = line.partition(":")
            if _VIRTUAL_NIC.match(name.strip()):
                continue
            f = rest.split()
            if len(f) >= 9:
                rx += float(f[0])
                tx += float(f[8])
                seen = True
        return (rx, tx) if seen else None

    # ── darwin
    @staticmethod
    def _darwin_top(lines: list[str]):
        cpu = load = None
        for line in lines:
            if line.startswith("CPU usage"):
                m = re.findall(r"([\d.]+)% (user|sys|idle)", line)
                d = {k: float(v) for v, k in m}
                if "idle" in d:
                    cpu = {"total": max(0.0, min(100.0, 100.0 - d["idle"])), "cores": []}
            elif line.startswith("Load Avg"):
                load = [float(x) for x in re.findall(r"[\d.]+", line)[:3]]
        return cpu, load

    @staticmethod
    def _darwin_mem(vm: list[str], memsize: list[str], swap: list[str]) -> dict | None:
        if not vm or not memsize:
            return None
        m = re.search(r"page size of (\d+)", vm[0])
        page = int(m.group(1)) if m else 4096
        kv = {}
        for line in vm[1:]:
            k, _, v = line.rpartition(":")
            n = _num(v.strip().rstrip("."))
            if n is not None:
                kv[k.strip().strip('"')] = n
        total = _num(memsize[0]) or 0
        # ≈ Activity Monitor "Memory Used" = app memory + wired + compressed
        app = kv.get("Anonymous pages", 0) - kv.get("Pages purgeable", 0)
        used = (
            max(app, 0) + kv.get("Pages wired down", 0) + kv.get("Pages occupied by compressor", 0)
        ) * page
        st = su = 0.0
        if swap:
            t = re.search(r"total = ([\d.]+)M", swap[0])
            u = re.search(r"used = ([\d.]+)M", swap[0])
            st = float(t.group(1)) * MIB if t else 0
            su = float(u.group(1)) * MIB if u else 0
        return {
            "total": int(total),
            "used": int(min(used, total)),
            "swap_total": int(st),
            "swap_used": int(su),
        }

    @staticmethod
    def _darwin_net(lines: list[str]) -> tuple[float, float] | None:
        rx = tx = 0.0
        seen = set()
        for line in lines:
            p = line.split()
            if len(p) < 8 or p[0] in seen or _VIRTUAL_NIC.match(p[0]):
                continue
            seen.add(p[0])
            # columns from the right: Ipkts Ierrs Ibytes Opkts Oerrs Obytes Coll
            rx += _num(p[-5]) or 0
            tx += _num(p[-2]) or 0
        return (rx, tx) if seen else None

    def _apple_gpu(self, lines: list[str]) -> dict | None:
        kv = {}
        for line in lines:
            m = re.match(r'"(.+?)"=(\d+)', line)
            if m:
                kv[m.group(1)] = float(m.group(2))
        if "Device Utilization %" not in kv:
            return None
        return {
            "index": 0, "uuid": "apple-gpu", "name": self.agpu_name, "util": kv["Device Utilization %"],
            "mem_util": None, "mem_used": int(kv.get("In use system memory", 0)), "mem_total": None,
            "temp": None, "power": None, "power_limit": None, "fan": None, "clock": None, "clock_max": None,
            "pstate": "", "procs": [], "unified": True,
        }  # fmt: skip

    # ── windows
    def _windows_cpu(self, lines: list[str]) -> dict | None:
        total, cores = None, []
        rows = []
        for line in lines:
            p = line.split("|")
            if len(p) == 3 and _num(p[1]) is not None and _num(p[2]) is not None:
                rows.append((p[0].strip(), float(p[1]), float(p[2])))
        # PercentProcessorTime raw is an *idle* 100ns counter (PERF_100NSEC_TIMER_INV):
        #   busy% = 100 * (1 - Δidle / Δtimestamp)
        for name, idle, ts in rows:
            prev = self._cpu_prev.get(name)
            self._cpu_prev[name] = (idle, ts)
            pct = None
            if prev and ts > prev[1]:
                pct = max(0.0, min(100.0, 100.0 * (1 - (idle - prev[0]) / (ts - prev[1]))))
            if name == "_Total":
                total = pct
            else:
                cores.append((name, pct))
        if total is None:
            return None
        cores.sort(key=lambda c: [int(x) for x in re.findall(r"\d+", c[0])] or [0])
        return {"total": total, "cores": [c[1] if c[1] is not None else 0.0 for c in cores]}

    @staticmethod
    def _windows_mem(lines: list[str]) -> dict | None:
        if not lines:
            return None
        p = lines[0].split("|")
        t, f = _num(p[0]), _num(p[1]) if len(p) > 1 else None
        if not t or f is None:
            return None
        return {"total": int(t * 1024), "used": int((t - f) * 1024), "swap_total": 0, "swap_used": 0}

    @staticmethod
    def _windows_net(lines: list[str]) -> tuple[float, float] | None:
        rx = tx = 0.0
        seen = False
        for line in lines:
            p = line.split("|")
            if len(p) != 3 or re.search(r"loopback|isatap|teredo|6to4|vEthernet", p[0], re.I):
                continue
            rx += _num(p[1]) or 0
            tx += _num(p[2]) or 0
            seen = True
        return (rx, tx) if seen else None

    # ── shared
    def _rate(self, cur: tuple[float, float] | None, now: float) -> dict | None:
        if cur is None:
            return None
        prev, self._net_prev = self._net_prev, (cur[0], cur[1], now)
        if prev is None or now <= prev[2] or cur[0] < prev[0] or cur[1] < prev[1]:
            return None
        dt = now - prev[2]
        return {"rx": (cur[0] - prev[0]) / dt, "tx": (cur[1] - prev[1]) / dt}
