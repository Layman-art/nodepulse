"""Passwordless setup: one dedicated key, installed once per node.

    nodepulse key show            → print the public key (paste it into a cloud console)
    nodepulse node add/bootstrap  → asks the node password ONCE in your terminal, installs the
                                    key, re-connects with the key to prove it works, forgets the password.

Windows specifics handled here:
  * admin accounts read C:\\ProgramData\\ssh\\administrators_authorized_keys (not ~/.ssh),
    which must be ACL'd to Administrators + SYSTEM only — done via SIDs, so it also works
    on localized (e.g. Chinese) Windows where group names are translated.
"""

from __future__ import annotations

import re
import socket
from collections.abc import Callable

from nodepulse import paths
from nodepulse.fleet import detect_os, gather_facts
from nodepulse.inventory import Inventory
from nodepulse.transport import AuthError, Pool, SSHTransport, TransportError, asyncssh, powershell, wire


def ensure_key() -> tuple[str, bool]:
    """Return (public key line, created_now)."""
    priv, pub = paths.private_key(), paths.public_key()
    if priv.exists() and pub.exists():
        return pub.read_text().strip(), False
    host = re.sub(r"[^A-Za-z0-9.-]", "", socket.gethostname().split(".")[0]) or "mac"
    key = asyncssh.generate_private_key("ssh-ed25519", comment=f"nodepulse@{host}")
    key.write_private_key(str(priv))
    key.write_public_key(str(pub))
    priv.chmod(0o600)
    return pub.read_text().strip(), True


def _check_pub(pub: str) -> str:
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/=]+( [A-Za-z0-9@._-]+)?", pub):
        raise ValueError("unexpected public key format")
    return pub


async def install_key(t: SSHTransport, os_name: str, facts: dict) -> list[str]:
    pub = _check_pub(ensure_key()[0])
    if os_name == "windows":
        admin = 1 if facts.get("admin") else 0
        ps = f"""$k='{pub}'
$t=@((Join-Path $env:USERPROFILE '.ssh\\authorized_keys'))
if({admin}){{$t+=(Join-Path $env:ProgramData 'ssh\\administrators_authorized_keys')}}
foreach($f in $t){{
 $d=Split-Path $f; if(!(Test-Path $d)){{New-Item -ItemType Directory -Path $d -Force|Out-Null}}
 $c=''; if(Test-Path $f){{$c=[IO.File]::ReadAllText($f)}}
 if(-not $c.Contains($k)){{Add-Content -Path $f -Value $k -Encoding ascii}}
 Write-Output "installed $f"
}}
if({admin}){{icacls (Join-Path $env:ProgramData 'ssh\\administrators_authorized_keys') /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null}}"""
        r = await t.run(
            powershell(ps, "install pubkey"), timeout=60, label="install pubkey → authorized_keys (windows)"
        )
    else:
        sh = (
            "umask 077; mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && "
            f"(grep -qxF '{pub}' ~/.ssh/authorized_keys || echo '{pub}' >> ~/.ssh/authorized_keys) && "
            'chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys && echo "installed $HOME/.ssh/authorized_keys"'
        )
        r = await t.run(sh, timeout=30, label="install pubkey → ~/.ssh/authorized_keys")
    where = [line[len("installed ") :] for line in r.stdout.splitlines() if line.startswith("installed ")]
    if not where:
        raise TransportError(f"key install failed: {(r.stdout + r.stderr).strip()[:300]}")
    return where


async def connect_and_describe(pool: Pool, inv: Inventory, name: str) -> dict:
    t = pool.transport(name)
    from nodepulse.fleet import ensure_os

    os_name = await ensure_os(t, inv)
    facts = await gather_facts(t, os_name)
    rtt = (await t.run("echo nodepulse", quiet=True)).ms
    return {"node": name, "os": os_name, "facts": facts, "rtt_ms": round(rtt, 2)}


async def bootstrap(pool: Pool, inv: Inventory, name: str, ask_password: Callable[[str], str | None]) -> dict:
    """Make key auth work for `name`. Returns a description of the node."""
    ensure_key()
    node = inv.get(name)
    if node.is_local:
        return await connect_and_describe(pool, inv, name)
    try:
        await pool.transport(name).connection()
        info = await connect_and_describe(pool, inv, name)
        info["key"] = "already authorized"
        return info
    except AuthError:
        pass

    pw = ask_password(f"{node.user or '(local user)'}@{node.host}:{node.port}")
    if not pw:
        raise AuthError(f"{name}: key not authorized and no password given. "
                        f"Alternative: add this line to the server's authorized_keys:\n{ensure_key()[0]}")  # fmt: skip
    await pool.drop(name)
    tp = pool.transport(name, password=pw)
    del pw
    await tp.connection()
    os_name = node.os or await detect_os(tp)
    inv.update_fields(name, os=os_name)
    facts = await gather_facts(tp, os_name)
    where = await install_key(tp, os_name, facts)
    await pool.drop(name)  # forget the password-authenticated connection

    try:
        await pool.transport(name).connection()
    except AuthError as e:
        hint = ""
        if os_name == "windows":
            hint = (" On Windows check C:\\ProgramData\\ssh\\sshd_config: PubkeyAuthentication yes, and the "
                    "'Match Group administrators' block; then `Restart-Service sshd`.")  # fmt: skip
        raise AuthError(f"{name}: key installed at {where} but key login still fails.{hint}") from e
    wire.log(name, "auth", f"key installed: {', '.join(where)}")
    info = await connect_and_describe(pool, inv, name)
    info["key"] = f"installed: {', '.join(where)}"
    return info
