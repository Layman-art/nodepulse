"""Parser, safety guard, and scheduler unit tests (no remote machine needed)."""

from nodepulse import paths, probes
from nodepulse.inventory import Node
from nodepulse.jobs import (
    Job,
    check_host_health,
    pick_cpu_node,
    pick_gpu,
    safe_cpu_threads,
    unix_script,
    windows_script,
)

LINUX_A = """\
noise from a login banner
@@NODEPULSE BEGIN 1764680000
@@cpu
cpu  1000 0 500 8000 500 0 0 0 0 0
cpu0 500 0 250 4000 250 0 0 0 0 0
cpu1 500 0 250 4000 250 0 0 0 0 0
@@mem
MemTotal:       49152000 kB
MemAvailable:   30000000 kB
SwapTotal:       8000000 kB
SwapFree:        7000000 kB
@@load
1.50 1.20 0.90 2/900 12345
@@net
    lo: 999999 0 0 0 0 0 0 0 999999 0 0 0 0 0 0 0
  eth0: 1000000 10 0 0 0 0 0 0 2000000 20 0 0 0 0 0 0
@@gpu
0, GPU-aaaa, NVIDIA GeForce RTX 5070, 87, 40, 9800, 12227, 66, 211.40, 250.00, 55, 2805, 3090, P2
@@gpuproc
GPU-aaaa, 4242, /usr/bin/python3, 9500
@@NODEPULSE END
"""

LINUX_B = """\
@@NODEPULSE BEGIN 1764680001
@@cpu
cpu  1600 0 700 8600 600 0 0 0 0 0
cpu0 900 0 350 4100 300 0 0 0 0 0
cpu1 700 0 350 4500 300 0 0 0 0 0
@@mem
MemTotal:       49152000 kB
MemAvailable:   29000000 kB
SwapTotal:       8000000 kB
SwapFree:        7000000 kB
@@load
1.60 1.20 0.90 2/900 12345
@@net
    lo: 999999 0 0 0 0 0 0 0 999999 0 0 0 0 0 0 0
  eth0: 3000000 10 0 0 0 0 0 0 2500000 20 0 0 0 0 0 0
@@gpu
0, GPU-aaaa, NVIDIA GeForce RTX 5070, 91, 41, 9810, 12227, 67, [N/A], [N/A], [N/A], 2805, 3090, P2
@@gpuproc
@@NODEPULSE END
"""

WIN_A = """\
@@NODEPULSE BEGIN 1764680000
@@wcpu
0|9000000|100000000
1|5000000|100000000
_Total|7000000|100000000
@@wmem
50331648|20000000
@@wnet
Intel[R] Ethernet Controller I226-V|1000|500
Loopback Pseudo-Interface 1|999|999
@@gpu
0, GPU-bbbb, NVIDIA GeForce RTX 4060 Laptop GPU, 12, 3, 700, 8188, 51, 14.20, 115.00, [N/A], 1500, 3105, P8
@@gpuproc
GPU-bbbb, 777, C:\\Users\\me\\miniconda3\\python.exe, [N/A]
@@NODEPULSE END
"""

WIN_B = """\
@@NODEPULSE BEGIN 1764680001
@@wcpu
0|10000000|110000000
1|5000000|110000000
_Total|7500000|110000000
@@wmem
50331648|19000000
@@wnet
Intel[R] Ethernet Controller I226-V|3000|1500
@@NODEPULSE END
"""


def _frames(text):
    fa = probes.FrameAssembler()
    return [f for f in (fa.feed(line) for line in text.splitlines()) if f]


def test_linux_frames_and_deltas():
    mc = probes.MetricsComputer("linux")
    (fa,) = _frames(LINUX_A)
    (fb,) = _frames(LINUX_B)
    a = mc.compute(fa, 100.0)
    assert a["cpu"] is None  # needs two frames for a delta
    assert a["gpus"][0]["procs"][0] == {"pid": 4242, "name": "python3", "mem": 9500 * 1024 * 1024}
    b = mc.compute(fb, 102.0)
    # total: busy Δ = (1600+700) - (1000+500) = 800 ; total Δ = 11500-10000 = 1500
    assert abs(b["cpu"]["total"] - 100 * 800 / 1500) < 1e-6
    assert len(b["cpu"]["cores"]) == 2
    assert b["mem"]["used"] == (49152000 - 29000000) * 1024
    assert b["load"] == [1.6, 1.2, 0.9]
    assert b["net"] == {"rx": 1000000.0, "tx": 250000.0}  # lo excluded, 2 s window
    g = b["gpus"][0]
    assert (
        g["util"] == 91 and g["power"] is None and g["fan"] is None and g["mem_total"] == 12227 * 1024 * 1024
    )


def test_windows_raw_counters():
    mc = probes.MetricsComputer("windows")
    (fa,) = _frames(WIN_A)
    (fb,) = _frames(WIN_B)
    a = mc.compute(fa, 10.0)
    assert a["cpu"] is None
    assert a["gpus"][0]["procs"][0]["name"] == "python.exe" and a["gpus"][0]["procs"][0]["mem"] is None
    b = mc.compute(fb, 11.0)
    # core0: idle Δ 1e6 over 1e7 → 90 % busy; core1: idle Δ 0 → 100 %
    assert [round(x) for x in b["cpu"]["cores"]] == [90, 100]
    assert round(b["cpu"]["total"]) == 95
    assert b["mem"]["used"] == (50331648 - 19000000) * 1024
    assert b["net"] == {"rx": 2000.0, "tx": 1000.0}


def test_darwin_parsers():
    mc = probes.MetricsComputer("darwin", agpu_name="Apple M1 Pro GPU")
    text = "\n".join([
        "@@NODEPULSE BEGIN 1", "@@mtop", "Load Avg: 4.35, 2.81, 3.61",
        "CPU usage: 4.39% user, 5.12% sys, 90.49% idle", "@@vmstat",
        "Mach Virtual Memory Statistics: (page size of 16384 bytes)", "Pages wired down:   100.",
        "Pages purgeable:   10.", "Anonymous pages:   1000.", "Pages occupied by compressor:   50.",
        "@@mmem", "34359738368", "@@swap", "total = 1024.00M  used = 512.00M  free = 512.00M  (encrypted)",
        "@@agpu", '"Device Utilization %"=37', '"In use system memory"=1048576',
        "@@mnet", "en0   1500  <Link#11>   aa:bb:cc:dd:ee:ff  10  0  5000  20  0  7000  0", "@@NODEPULSE END",
    ])  # fmt: skip
    (f,) = _frames(text)
    s = mc.compute(f, 1.0)
    assert round(s["cpu"]["total"], 2) == 9.51
    assert s["load"] == [4.35, 2.81, 3.61]
    assert s["mem"]["used"] == (990 + 100 + 50) * 16384
    assert s["mem"]["swap_used"] == 512 * 1024 * 1024
    assert s["gpus"][0]["util"] == 37 and s["gpus"][0]["unified"]


def test_facts_parsing():
    f = probes.parse_facts(
        "hostname=DESK\nthreads=24\nmem_kb=50331648\nadmin=1\ngpu=0|NVIDIA GeForce RTX 5070|12227|581.57\n"
    )
    assert f["threads"] == 24 and f["admin"] == 1 and f["mem_total"] == 50331648 * 1024
    assert f["gpus"] == [
        {"index": 0, "name": "NVIDIA GeForce RTX 5070", "mem_total": 12227 * 1024 * 1024, "driver": "581.57"}
    ]


def test_nvidia_error_lines_are_skipped():
    assert (
        probes.parse_nvidia(["NVIDIA-SMI has failed because it couldn't communicate with the NVIDIA driver."])
        == []
    )


def test_pick_gpu_prefers_idle_respects_vram_and_guards():
    G = 1024**3
    view = {
        "desk": [{"index": 0, "util": 95, "mem_used": 10 * G, "mem_total": 12 * G, "temp": 78}],
        "laptop": [{"index": 0, "util": 5, "mem_used": 1 * G, "mem_total": 8 * G, "temp": 55}],
        "hotbox": [{"index": 0, "util": 0, "mem_used": 0, "mem_total": 24 * G, "temp": 93}],
        "mac": [{"index": 0, "util": 0, "mem_used": 0, "mem_total": None, "unified": True}],
    }
    # Overheating hotbox (>=90C) is skipped; laptop wins over desk
    assert pick_gpu(view) == ("laptop", 0)
    assert pick_gpu(view, min_free=7.5 * G) is None
    assert pick_gpu(view, only="desk") == ("desk", 0)
    # Host in unhealthy set (e.g. critically low host RAM) is skipped
    assert pick_gpu(view, unhealthy={"laptop"}) == ("desk", 0)


def test_host_crash_prevention_guards_allow_100pct_gpu():
    G = 1024**3
    node = Node(name="desk", min_free_ram_gb=2.0, max_gpu_temp=90)
    # GPU at 100% utilization with healthy RAM and 78°C is allowed!
    healthy_snap = {
        "mem": {"total": 32 * G, "used": 20 * G},
        "gpus": [{"index": 0, "util": 100, "temp": 78}],
    }
    assert check_host_health(healthy_snap, node, gpus="0") is None

    # Critically low host RAM (< 2 GB free) is rejected to prevent OOM crash
    low_ram_snap = {
        "mem": {"total": 32 * G, "used": 31 * G},
        "gpus": [{"index": 0, "util": 0, "temp": 40}],
    }
    assert check_host_health(low_ram_snap, node, gpus="0") is not None

    # Critical thermal runaway (>= 90°C) is rejected
    overheat_snap = {
        "mem": {"total": 32 * G, "used": 10 * G},
        "gpus": [{"index": 0, "util": 100, "temp": 92}],
    }
    assert check_host_health(overheat_snap, node, gpus="0") is not None


def test_safe_cpu_threads_and_pick_cpu_node():
    assert safe_cpu_threads(24) == 18
    assert safe_cpu_threads(20) == 15
    assert safe_cpu_threads(10) == 7
    assert safe_cpu_threads(4) == 3
    assert safe_cpu_threads(2) == 1
    assert safe_cpu_threads(24, override=12) == 12

    G = 1024**3
    nodes_info = {
        "saturated": {
            "node": Node(name="saturated"),
            "snap": {"cpu": {"total": 92}, "mem": {"total": 32 * G, "used": 10 * G}},
            "facts": {"threads": 32},
        },
        "oom_risk": {
            "node": Node(name="oom_risk"),
            "snap": {"cpu": {"total": 5}, "mem": {"total": 16 * G, "used": 15 * G}},
            "facts": {"threads": 16},
        },
        "healthy": {
            "node": Node(name="healthy"),
            "snap": {"cpu": {"total": 15}, "mem": {"total": 32 * G, "used": 12 * G}},
            "facts": {"threads": 24},
        },
    }
    assert pick_cpu_node(nodes_info) == "healthy"


def test_job_scripts_include_crash_guards():
    n = Node(name="desk", env_setup="conda activate torch")
    j = Job(
        id="abcd1234",
        node="desk",
        command="python train.py --lr 3e-4",
        workdir="~/.nodepulse/work/p",
        gpus="1",
        created=0,
    )
    u = unix_script(j, n, cpu_threads=16, safe=True)
    assert (
        'cd "$HOME/.nodepulse/work/p"' in u
        and "export CUDA_VISIBLE_DEVICES=1" in u
        and "renice -n 10 $$" in u
        and "/proc/self/oom_score_adj" in u
        and 'export OMP_NUM_THREADS="${OMP_NUM_THREADS:-16}"' in u
        and u.rstrip().endswith("--lr 3e-4")
    )
    w = windows_script(j, n, cpu_threads=16, safe=True)
    assert (
        'cd /d "%USERPROFILE%\\.nodepulse\\work\\p"' in w
        and "set CUDA_VISIBLE_DEVICES=1" in w
        and "if not defined OMP_NUM_THREADS set OMP_NUM_THREADS=16" in w
        and "\r\n" in w
    )


def test_legacy_rigdeck_home_fallback(tmp_path, monkeypatch):
    monkeypatch.delenv("NODEPULSE_HOME", raising=False)
    monkeypatch.delenv("RIGDECK_HOME", raising=False)
    monkeypatch.setattr(paths.Path, "home", staticmethod(lambda: tmp_path))
    legacy = tmp_path / ".rigdeck"
    legacy.mkdir(mode=0o700)
    assert paths.home() == legacy


def test_android_termux_fallback():
    mc = probes.MetricsComputer("linux")
    # Android 11+ restricts /proc/stat, /proc/loadavg, and /proc/net/dev — sections exist but can be empty.
    text = "\n".join([
        "@@NODEPULSE BEGIN 1764680000",
        "@@acpu",
        "18.5",
        "@@mem",
        "MemTotal:       16384000 kB",
        "MemAvailable:   10000000 kB",
        "@@load",
        "@@net",
        "@@NODEPULSE END",
    ])
    (f,) = _frames(text)
    s = mc.compute(f, 1.0)
    assert s["cpu"] == {"total": 18.5, "cores": []}
    assert s["mem"]["used"] == (16384000 - 10000000) * 1024
    assert s["load"] is None
    assert s["net"] is None

    # Comma-separated `uptime` fallback when /proc/loadavg is unreadable.
    text_uptime = "\n".join([
        "@@NODEPULSE BEGIN 1764680001",
        "@@acpu",
        "2.3",
        "@@mem",
        "MemTotal:       16384000 kB",
        "MemAvailable:   10000000 kB",
        "@@load",
        "14.13, 13.91, 14.18",
        "@@net",
        "@@NODEPULSE END",
    ])
    (f2,) = _frames(text_uptime)
    s2 = mc.compute(f2, 2.0)
    assert s2["load"] == [14.13, 13.91, 14.18]


def test_windows_probe_fits_cmd_line_limit():
    # cmd.exe caps a command line at 8191 chars; the encoded probe must stay below it.
    assert len(probes.probe_command("windows", 1.0)) < 8000
