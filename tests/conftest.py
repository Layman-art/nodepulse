"""Test fixtures, including a real in-process SSH server (asyncssh) so the whole SSH path —
host-key pinning, password bootstrap, key install, probes, SFTP sync, detached jobs — is
exercised end to end without any external machine."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

import pytest

from nodepulse.transport import asyncssh


@pytest.fixture
def np_home(tmp_path, monkeypatch):
    home = tmp_path / "nodepulse-home"
    monkeypatch.setenv("NODEPULSE_HOME", str(home))
    monkeypatch.delenv("RIGDECK_HOME", raising=False)
    return home


class _Server(asyncssh.SSHServer):
    def __init__(self, home, password):
        self.home, self.password = home, password

    def begin_auth(self, username):
        return True

    def password_auth_supported(self):
        return True

    def validate_password(self, username, password):
        return password == self.password

    def public_key_auth_supported(self):
        return True

    def validate_public_key(self, username, key):
        ak = self.home / ".ssh" / "authorized_keys"
        if not ak.exists():
            return False
        mine = key.export_public_key("openssh").decode().split()[1]
        return any(len(line.split()) > 1 and line.split()[1] == mine for line in ak.read_text().splitlines())


@pytest.fixture
async def ssh_server(tmp_path):
    """Yields (port, remote_home, password). Commands run via /bin/sh with HOME=remote_home."""
    remote_home = tmp_path / "remote-home"
    remote_home.mkdir()
    password = "correct horse"
    host_key = asyncssh.generate_private_key("ssh-ed25519")

    async def handle(process: asyncssh.SSHServerProcess):
        env = {**os.environ, "HOME": str(remote_home)}
        local = await asyncio.create_subprocess_shell(
            process.command or "true", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=env, cwd=remote_home, start_new_session=True,
        )  # fmt: skip
        await process.redirect(stdin=local.stdin, stdout=local.stdout, stderr=local.stderr)
        done = asyncio.ensure_future(local.wait())
        closed = asyncio.ensure_future(process.channel.wait_closed())
        await asyncio.wait({done, closed}, return_when=asyncio.FIRST_COMPLETED)
        if not done.done():  # client hung up: kill like sshd would (SIGHUP to the session)
            with contextlib.suppress(ProcessLookupError):
                os.killpg(local.pid, signal.SIGTERM)
            await done
        else:
            await process.stdout.drain()
            process.exit(done.result())
        closed.cancel()

    server = await asyncssh.create_server(
        lambda: _Server(remote_home, password), "127.0.0.1", 0, server_host_keys=[host_key],
        process_factory=handle, sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=str(remote_home).encode()),
        encoding=None,
    )  # fmt: skip
    port = server.sockets[0].getsockname()[1]
    try:
        yield port, remote_home, password
    finally:
        server.close()
        await server.wait_closed()
