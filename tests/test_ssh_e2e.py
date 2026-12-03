import asyncio

import pytest

from nodepulse import paths
from nodepulse.bootstrap import bootstrap, ensure_key
from nodepulse.cli import sample_once
from nodepulse.inventory import Inventory, Node
from nodepulse.jobs import JobRunner, JobStore
from nodepulse.transport import AuthError, Pool, TransportError, wire


async def test_full_ssh_lifecycle(np_home, ssh_server, tmp_path):
    port, remote_home, password = ssh_server
    inv = Inventory()
    inv.add(Node(name="box", host="127.0.0.1", port=port, user="tester"))
    pool = Pool(inv)
    try:
        # 1. no key installed yet, no password → clear AuthError that includes the pubkey
        with pytest.raises(AuthError) as ei:
            await bootstrap(pool, inv, "box", lambda target: None)
        assert "ssh-ed25519" in str(ei.value)

        # 2. bootstrap with the password once → key installed, key-only login verified
        prompts = []
        info = await bootstrap(pool, inv, "box", lambda target: prompts.append(target) or password)
        assert prompts == [f"tester@127.0.0.1:{port}"]
        assert "installed" in info["key"]
        assert ensure_key()[0] in (remote_home / ".ssh" / "authorized_keys").read_text()
        assert info["os"] in ("darwin", "linux")
        assert inv.get("box").os == info["os"]
        assert f"[127.0.0.1]:{port}" in paths.known_hosts().read_text()

        # 3. second bootstrap: key already authorized, no password asked
        info2 = await bootstrap(pool, inv, "box", lambda t: pytest.fail("password must not be asked"))
        assert info2["key"] == "already authorized"

        # 4. probe over SSH yields real metrics
        res = await sample_once(pool, inv, "box")
        assert res["metrics"]["cpu"]["total"] >= 0
        assert res["metrics"]["mem"]["total"] > 0

        # 5. sync a project + run a detached job inside it
        proj = tmp_path / "proj"
        (proj / "pkg").mkdir(parents=True)
        (proj / "train.py").write_text(
            "import pathlib; print('epoch', 1, pathlib.Path('pkg/data.txt').read_text())\n"
        )
        (proj / "pkg" / "data.txt").write_text("payload-42")
        (proj / "__pycache__").mkdir()
        (proj / "__pycache__" / "junk.pyc").write_text("x")
        runner = JobRunner(inv, pool, JobStore())
        job = await runner.submit("box", "python3 train.py", gpus="none", sync=str(proj))
        assert job.workdir == "~/.nodepulse/work/proj"
        assert (remote_home / ".nodepulse/work/proj/pkg/data.txt").read_text() == "payload-42"
        assert not (remote_home / ".nodepulse/work/proj/__pycache__").exists()
        for _ in range(50):
            job = await runner.refresh(job)
            if not job.active:
                break
            await asyncio.sleep(0.2)
        assert job.status == "done" and job.exit_code == 0
        log, off = await runner.read_log(job)
        assert "epoch 1 payload-42" in log.decode()
        log2, _ = await runner.read_log(job, off)
        assert log2 == b""

        # 6. re-sync skips unchanged files
        await runner.sync(pool.transport("box"), str(proj))
        assert any("0 sent" in e["text"] for e in wire.tail(20) if e["kind"] == "sftp")
    finally:
        await pool.close_all()


async def test_host_key_change_is_refused(np_home, ssh_server):
    port, _, _ = ssh_server
    inv = Inventory()
    inv.add(Node(name="box", host="127.0.0.1", port=port, user="tester"))
    paths.known_hosts().write_text(
        f"[127.0.0.1]:{port} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBogusBogusBogusBogusBogusBogusBogusBogus00\n"
    )
    pool = Pool(inv)
    try:
        with pytest.raises(TransportError, match="HOST KEY|verif|Host key"):
            await pool.transport("box").connection()
    finally:
        await pool.close_all()


async def test_sweep_fans_out_and_pull_brings_results_back(np_home, ssh_server, tmp_path):
    from nodepulse.sweep import run_sweep

    port, remote_home, password = ssh_server
    inv = Inventory()
    inv.add(Node(name="box", host="127.0.0.1", port=port, user="tester"))
    pool = Pool(inv)
    try:
        await bootstrap(pool, inv, "box", lambda t: password)
        runner = JobRunner(inv, pool, JobStore())
        G = 1024**3

        async def fake_view(cands):  # pretend "box" has two idle 24 GB cards
            return {
                c: [{"index": i, "util": 0, "mem_used": 0, "mem_total": 24 * G} for i in (0, 1)]
                for c in cands
                if c == "box"
            }

        runner._gpu_view = fake_view
        proj = tmp_path / "exp"
        proj.mkdir()
        (proj / "run.sh").write_text(
            'mkdir -p out && echo "run=$1 gpu=$CUDA_VISIBLE_DEVICES" > out/r$1.txt; sleep 1\n'
        )
        events = []
        cmds = ["sh run.sh {i}" for _ in range(5)]
        done = await run_sweep(
            runner, cmds, sync=str(proj), poll=0.3, on_event=lambda k, i: events.append((k, i))
        )
        assert [j.status for j in done] == ["done"] * 5
        starts = [i for k, i in events if k == "start"]
        assert {s["slot"] for s in starts} == {"box:0", "box:1"}
        assert max(s["running"] for s in starts) == 2  # both cards busy at once
        outs = sorted((remote_home / ".nodepulse/work/exp/out").glob("r*.txt"))
        assert len(outs) == 5 and all("gpu=" in p.read_text() for p in outs)

        # occupancy-aware auto placement: a card with a running job is avoided
        long_job = await runner.submit("box", "sleep 5", gpus="0")
        auto = await runner.submit("box", "true", gpus="auto")
        assert auto.gpus == "1"
        await runner.kill(long_job)

        dest = tmp_path / "back"
        out, files, nbytes = await runner.pull(done[0], "out", str(dest))
        assert (dest / "out").is_dir() and len(list((dest / "out").glob("r*.txt"))) == 5
        assert (dest / "nodepulse-job.log").exists() and files >= 6
    finally:
        await pool.close_all()
