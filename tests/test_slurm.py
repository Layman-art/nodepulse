import asyncio
import json
import socket
import sqlite3
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import asyncssh
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from nodepulse import paths
from nodepulse.inventory import Inventory, Node
from nodepulse.server import create_app, load_token
from nodepulse.slurm import (
    CreateInstance,
    SlurmService,
    SlurmSettings,
    SlurmStore,
    import_from_research_compute,
    parse_nodes,
    parse_partitions,
    queue_rows,
    render_script,
)
from nodepulse.slurm import transport as slurm_transport
from nodepulse.slurm.cluster import fields


@pytest.fixture
def slurm_svc(tmp_path, np_home):
    key = tmp_path / "id_ed25519"
    key.write_text("dummy")
    kh = tmp_path / "known_hosts"
    kh.write_text("login.example ssh-ed25519 AAAA\n")
    settings = SlurmSettings(
        base_dir=tmp_path,
        host="login.example",
        port=22,
        username="researcher",
        private_key=key,
        passphrase_file=None,
        known_hosts=kh,
        timeout=10.0,
        slurm_bin="/slurm/bin",
        remote_root="/work/rc",
        partitions=("a01", "h01"),
        poll_seconds=20.0,
    )
    store = SlurmStore(tmp_path / "instances.db")
    transport = SimpleNamespace(run=AsyncMock(), read=AsyncMock(), write=AsyncMock(), close=AsyncMock())
    svc = SlurmService(settings, store, transport)
    svc.slurm = SimpleNamespace(
        submit=AsyncMock(return_value="12345"),
        queue=AsyncMock(return_value={}),
        accounting=AsyncMock(return_value=[]),
        destroy=AsyncMock(),
        command=AsyncMock(return_value=""),
    )
    yield svc
    store.close()


# ───────────────────────────────────────────────────────────── cluster parsers
def test_node_inventory_distinguishes_allocations_from_usage():
    nodes = parse_nodes(
        "NodeName=g01 CPUAlloc=8 CPUEfctv=32 CPULoad=1.2 RealMemory=64000 AllocMem=8000 FreeMem=55000 "
        "State=MIXED Partitions=a01,a02 Gres=gpu:a800:8(S:0-1) CfgTRES=cpu=32,gres/gpu=8 AllocTRES=cpu=8,gres/gpu=3"
    )
    assert nodes[0]["cpu_remaining"] == 24
    assert nodes[0]["gpu_remaining"] == 5
    assert nodes[0]["gpu_model"] == "a800"
    assert nodes[0]["cpu_load"] == 1.2
    assert nodes[0]["memory_allocated_mib"] == 8000


def test_down_nodes_not_counted_as_remaining_capacity():
    nodes = parse_nodes(
        "NodeName=g01 CPUAlloc=0 CPUEfctv=32 State=DOWN+DRAIN Partitions=a01 "
        "CfgTRES=cpu=32,gres/gpu=8 AllocTRES= Reason=maintenance ongoing"
    )
    parts = parse_partitions("PartitionName=a01 State=UP MaxTime=UNLIMITED AllowAccounts=ALL", nodes)
    assert parts[0]["gpu_total"] == 8
    assert parts[0]["gpu_remaining"] == 0
    assert nodes[0]["reason"] == "maintenance ongoing"


def test_unknown_numeric_readings_and_field_parser():
    node = parse_nodes("NodeName=g01 State=UNKNOWN CPUAlloc=N/A CPUEfctv=32 CPULoad=N/A FreeMem=N/A")[0]
    assert node["cpu_remaining"] is None
    assert node["memory_free_mib"] is None
    parsed = fields("NodeName=g01 OS=Linux Ubuntu SMP AllocTRES= CurrentWatts=0")
    assert parsed["OS"] == "Linux Ubuntu SMP"
    assert parsed["AllocTRES"] == ""


def test_parse_pending_reason():
    row = queue_rows("123|rc-abc|PENDING||0:00|4:00:00|Resources|16|64G\n")["123"]
    assert row["state"] == "PENDING"
    assert row["reason"] == "Resources"


# ───────────────────────────────────────────────────────────── instance safety & lifecycle
def test_reject_directive_injection_and_allow_unlimited_walltime(slurm_svc):
    with pytest.raises(ValidationError):
        CreateInstance(name="safe", partition="a01\n#SBATCH --exclusive")
    with pytest.raises(ValidationError):
        CreateInstance(name="bad\nname", partition="a01")
    spec = CreateInstance(name="A800 · 不限时", partition="a01", cpus=32, memory="256G", gpus=1, walltime="00:00:00", node="")
    assert spec.node is None
    source = render_script(slurm_svc.settings, str(uuid.uuid4()), spec)
    assert "#SBATCH --ntasks=1" in source
    assert "#SBATCH --cpus-per-task=32" in source
    assert "#SBATCH --gres=gpu:1" in source
    assert "#SBATCH --time=00:00:00" in source
    assert "while true" in source
    assert "kill 0" not in source


async def test_idempotent_create_and_conflict_rejection(slurm_svc):
    spec = CreateInstance(name="exp1", partition="a01", gpus=1)
    req_id = str(uuid.uuid4())
    first, second = await asyncio.gather(slurm_svc.create(spec, req_id), slurm_svc.create(spec, req_id))
    assert first["id"] == second["id"]
    assert slurm_svc.slurm.submit.await_count == 1
    with pytest.raises(ValueError, match="同一申请编号"):
        await slurm_svc.create(CreateInstance(name="exp2", partition="a01", gpus=2), req_id)


async def test_timeout_reconciles_without_resubmission(slurm_svc):
    req_id = str(uuid.uuid4())
    slurm_svc.slurm.submit.side_effect = TimeoutError("reply lost")
    item = await slurm_svc.create(CreateInstance(name="exp", partition="a01"), req_id)
    assert item["submission"] == "uncertain"
    slurm_svc.slurm.queue.return_value = {
        "12345": {"job_id": "12345", "job_name": f"rc-{req_id}", "state": "PENDING"}
    }
    await slurm_svc.refresh()
    reconciled = slurm_svc.store.get(req_id)
    assert reconciled["job_id"] == "12345"
    assert reconciled["submission"] == "accepted"
    assert slurm_svc.slurm.submit.await_count == 1


async def test_missing_queue_and_independent_access_and_explicit_destroy(slurm_svc):
    item = await slurm_svc.create(CreateInstance(name="exp", partition="a01"), str(uuid.uuid4()))
    await slurm_svc.refresh()
    assert slurm_svc.store.get(item["id"])["scheduler"]["state"] == "AWAITING_ACCOUNTING"

    slurm_svc.slurm.queue.return_value = {
        "12345": {"job_id": "12345", "job_name": f"rc-{item['id']}", "state": "RUNNING", "node": "g13"}
    }
    slurm_svc.transport.read.side_effect = OSError("node unavailable")
    await slurm_svc.refresh()
    val = slurm_svc.store.get(item["id"])
    assert val["scheduler"]["state"] == "RUNNING"
    assert val["access"]["state"] == "unavailable"

    # Wrong job identity refuses destroy
    slurm_svc.slurm.queue.return_value = {"12345": {"job_name": "someone-else"}}
    with pytest.raises(ValueError, match="身份"):
        await slurm_svc.destroy(item["id"])
    slurm_svc.slurm.destroy.assert_not_awaited()

    # Exact identity cancels and marks destroy_requested_at without fabricating CANCELLED
    slurm_svc.slurm.queue.return_value = {"12345": {"job_name": f"rc-{item['id']}"}}
    res = await slurm_svc.destroy(item["id"])
    slurm_svc.slurm.destroy.assert_awaited_once_with("12345")
    assert res["destroy_requested_at"]
    assert res["scheduler"]["state"] != "CANCELLED"

    # Finished instance cannot export stale connection
    val = slurm_svc.store.get(item["id"])
    val["scheduler"] = {"state": "CANCELLED"}
    val["access"] = {"endpoint": {"host": "g13", "port": 25000, "public_key": "ssh-ed25519 AAAA"}}
    slurm_svc.store.put(val)
    with pytest.raises(ValueError, match="已结束"):
        slurm_svc.connection_info(item["id"])


# ───────────────────────────────────────────────────────────── Overview Inventory Bridge
async def test_running_instance_auto_syncs_and_unmounts_on_terminal(slurm_svc, np_home):
    # Pre-existing manual node must stay untouched
    inv = Inventory()
    inv.add(Node(name="desk", kind="ssh", host="192.168.1.20", user="me"))

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    pub_str = host_key.export_public_key("openssh").decode().strip()

    item = await slurm_svc.create(
        CreateInstance(name="A800 训练", partition="a01", cpus=32, memory="256G", gpus=1),
        str(uuid.uuid4()),
    )
    slurm_svc.slurm.queue.return_value = {
        "12345": {
            "job_id": "12345",
            "job_name": f"rc-{item['id']}",
            "state": "RUNNING",
            "node": "g13",
            "time_left": "UNLIMITED",
        }
    }
    base = f"/work/rc/{item['id']}"

    async def fake_read(path):
        if path == f"{base}/endpoint":
            return f"{item['id']}\n12345\ng13\n24345\n"
        if path == f"{base}/host_key.pub":
            return pub_str + "\n"
        raise FileNotFoundError(path)

    slurm_svc.transport.read.side_effect = fake_read
    fake_conn = SimpleNamespace(close=Mock(), wait_closed=AsyncMock())
    slurm_svc.node_connection = AsyncMock(return_value=fake_conn)

    changed = await slurm_svc.refresh()
    assert changed is True

    inv2 = Inventory()
    assert "desk" in inv2.nodes
    assert "slurm-g13" in inv2.nodes
    node = inv2.nodes["slurm-g13"]
    assert node.host == "g13" and node.port == 24345 and node.user == "researcher"
    assert node.slurm_instance == item["id"]
    assert "slurm" in node.tags and "a01" in node.tags and "1GPU" in node.tags

    # Lookup works via UUID prefix, job_id, or synced node name
    assert slurm_svc.store.find(item["id"][:8])["id"] == item["id"]
    assert slurm_svc.store.find("12345")["id"] == item["id"]
    assert slurm_svc.store.find("slurm-g13")["id"] == item["id"]

    # Connection info includes nodepulse_node and writes ssh_config
    conn = slurm_svc.connection_info("slurm-g13")
    assert conn["nodepulse_node"] == "slurm-g13"
    assert f"rc-{item['id']}" in conn["command"]

    # Temporary login-node error must NOT remove running node from Overview
    slurm_svc.slurm.queue.side_effect = RuntimeError("campus wifi dropped")
    assert await slurm_svc.refresh() is False
    assert "slurm-g13" in Inventory().nodes

    # Terminal state removes ephemeral Slurm node, keeping manual node intact
    slurm_svc.slurm.queue.side_effect = None
    slurm_svc.slurm.queue.return_value = {}
    slurm_svc.slurm.accounting.return_value = [
        {"job_id": "12345", "job_name": f"rc-{item['id']}", "state": "CANCELLED", "exit_code": "0:0"}
    ]
    assert await slurm_svc.refresh() is True
    inv3 = Inventory()
    assert "slurm-g13" not in inv3.nodes
    assert "desk" in inv3.nodes


# ───────────────────────────────────────────────────────────── macOS bind_interface transport
@pytest.mark.parametrize("failure", [OSError("unreachable"), asyncio.CancelledError()])
async def test_bound_socket_closes_on_connect_failure(monkeypatch, failure):
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(slurm_transport.sys, "platform", "darwin")
    monkeypatch.setattr(slurm_transport.socket, "if_nametoindex", Mock(return_value=7))
    monkeypatch.setattr(
        loop,
        "getaddrinfo",
        AsyncMock(return_value=[(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.1", 22))]),
    )
    monkeypatch.setattr(loop, "sock_connect", AsyncMock(side_effect=failure))
    sock = Mock()
    monkeypatch.setattr(slurm_transport.socket, "socket", Mock(return_value=sock))
    with pytest.raises((RuntimeError, asyncio.CancelledError)):
        await slurm_transport.open_bound_socket("192.0.2.1", 22, "en0")
    sock.setsockopt.assert_called_once_with(socket.IPPROTO_IP, 25, 7)
    sock.close.assert_called_once()


async def test_missing_interface_never_falls_back_to_vpn(monkeypatch):
    monkeypatch.setattr(slurm_transport.sys, "platform", "darwin")
    monkeypatch.setattr(slurm_transport.socket, "if_nametoindex", Mock(side_effect=OSError()))
    factory = Mock()
    monkeypatch.setattr(slurm_transport.socket, "socket", factory)
    with pytest.raises(RuntimeError, match="网卡 en0 不存在"):
        await slurm_transport.open_bound_socket("192.0.2.1", 22, "en0")
    factory.assert_not_called()


# ───────────────────────────────────────────────────────────── ResearchCompute import & HTTP API
def test_import_research_compute_and_server_api(tmp_path, np_home):
    src = tmp_path / "ResearchCompute"
    (src / "config" / "secrets").mkdir(parents=True)
    (src / "runtime").mkdir(parents=True)
    (src / "config" / "secrets" / "identity").write_text("PRIVATE-KEY-CONTENT")
    (src / "config" / "secrets" / "passphrase.txt").write_text("super-secret-passphrase")
    (src / "config" / "known_hosts").write_text("192.0.2.10 ssh-ed25519 AAAA\n")
    (src / "config" / "platform.toml").write_text(
        '[ssh]\nhost = "192.0.2.10"\nport = 22\nusername = "alice"\n'
        'private_key = "secrets/identity"\npassphrase_file = "secrets/passphrase.txt"\n'
        'known_hosts = "known_hosts"\nbind_interface = "en0"\n\n'
        '[platform]\nslurm_bin = "/rmprog/slurm/bin"\nremote_root = "/work/alice/rc"\n'
        'partitions = ["a01", "h01"]\npoll_seconds = 20\n'
    )
    old_id = str(uuid.uuid4())
    db = sqlite3.connect(src / "runtime" / "console.db")
    db.execute("CREATE TABLE instances(id TEXT PRIMARY KEY, document TEXT NOT NULL)")
    db.execute(
        "INSERT INTO instances VALUES (?, ?)",
        (
            old_id,
            json.dumps(
                {
                    "id": old_id,
                    "name": "历史 A800",
                    "request": {"name": "历史 A800", "partition": "a01", "cpus": 8, "memory": "32G", "gpus": 1, "walltime": "04:00:00", "node": None},
                    "job_id": "999",
                    "scheduler": {"state": "CANCELLED"},
                    "access": {},
                    "note": "",
                }
            ),
        ),
    )
    db.commit()
    db.close()

    # Import directly and check permissions + no secret leakage
    res = import_from_research_compute(src)
    assert res["imported"] is True
    assert res["instances_imported"] == 1
    assert "super-secret-passphrase" not in json.dumps(res)
    assert (paths.slurm_dir() / "secrets" / "identity").stat().st_mode & 0o077 == 0
    assert (paths.slurm_dir() / "secrets" / "passphrase.txt").stat().st_mode & 0o077 == 0

    # Test server Slurm HTTP API & auth guards
    app = create_app(Inventory(), port=7310, allowed_hosts={"testserver"})
    with TestClient(app) as c:
        token = load_token()
        auth = {"x-nodepulse-token": token}

        ov = c.get("/api/slurm/overview").json()
        assert ov["configured"] is True
        assert ov["config"]["host"] == "192.0.2.10"
        assert ov["config"]["bind_interface"] == "en0"
        assert ov["config"]["has_passphrase"] is True
        assert "super-secret-passphrase" not in json.dumps(ov)
        assert len(ov["instances"]) == 1

        # Missing token blocked
        assert c.patch(f"/api/slurm/instances/{old_id}/note", json={"note": "hi"}).status_code == 403
        # Valid note update works
        r = c.patch(f"/api/slurm/instances/{old_id}/note", json={"note": "A800 baseline"}, headers=auth)
        assert r.status_code == 200 and r.json()["note"] == "A800 baseline"
        # Missing Idempotency-Key rejected
        r2 = c.post(
            "/api/slurm/instances",
            json={"name": "test", "partition": "a01", "cpus": 4, "memory": "8G", "gpus": 1, "walltime": "04:00:00"},
            headers=auth,
        )
        assert r2.status_code == 400
