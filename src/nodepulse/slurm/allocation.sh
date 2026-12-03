#!/bin/bash
# Generated SBATCH options are inserted above this body.
set -u
umask 077
JOB_ROOT=__JOB_ROOT__
INSTANCE_ID=__INSTANCE_ID__
RUN_ROOT="${TMPDIR:-/tmp}/rc-${USER}-${SLURM_JOB_ID}"
mkdir -p "$JOB_ROOT" "$RUN_ROOT"
SSHD_PID=""
cleanup() {
  [ -z "$SSHD_PID" ] || kill "$SSHD_PID" 2>/dev/null || true
  printf '%s\n' stopped > "$JOB_ROOT/access-status.tmp"
  mv "$JOB_ROOT/access-status.tmp" "$JOB_ROOT/access-status"
}
trap 'exit 0' TERM INT
trap cleanup EXIT
if [ ! -s "$RUN_ROOT/host_key" ]; then
  ssh-keygen -q -t ed25519 -N '' -f "$RUN_ROOT/host_key"
fi
cp "$RUN_ROOT/host_key.pub" "$JOB_ROOT/host_key.pub.tmp"
mv "$JOB_ROOT/host_key.pub.tmp" "$JOB_ROOT/host_key.pub"
PORT=$((22000 + SLURM_JOB_ID % 20000))
RETRIES=0
while true; do
  if [ -z "$SSHD_PID" ] || ! kill -0 "$SSHD_PID" 2>/dev/null; then
    printf '%s\n' starting > "$JOB_ROOT/access-status"
    while ss -ltnH 2>/dev/null | awk '{print $4}' | grep -Eq "(^|:)${PORT}$"; do
      PORT=$((PORT + 1))
      [ "$PORT" -lt 62000 ] || PORT=22000
    done
    cat > "$RUN_ROOT/sshd_config" <<EOF
Port $PORT
ListenAddress 0.0.0.0
HostKey $RUN_ROOT/host_key
PidFile $RUN_ROOT/sshd.pid
AuthorizedKeysFile %h/.ssh/authorized_keys
PasswordAuthentication no
PubkeyAuthentication yes
KbdInteractiveAuthentication no
UsePAM no
StrictModes yes
PermitRootLogin no
AllowUsers $USER
AllowTcpForwarding yes
Subsystem sftp internal-sftp
EOF
    /usr/sbin/sshd -D -f "$RUN_ROOT/sshd_config" -E "$JOB_ROOT/sshd.log" &
    SSHD_PID=$!
    READY=0
    for _ in $(seq 1 30); do
      if kill -0 "$SSHD_PID" 2>/dev/null && (echo >/dev/tcp/127.0.0.1/$PORT) 2>/dev/null; then
        READY=1
        break
      fi
      sleep 0.2
    done
    if [ "$READY" = 1 ]; then
      printf '%s\n' "$INSTANCE_ID" "$SLURM_JOB_ID" "$(hostname)" "$PORT" > "$JOB_ROOT/endpoint.tmp"
      mv "$JOB_ROOT/endpoint.tmp" "$JOB_ROOT/endpoint"
      printf '%s\n' ready > "$JOB_ROOT/access-status"
      RETRIES=0
    else
      kill "$SSHD_PID" 2>/dev/null || true
      wait "$SSHD_PID" 2>/dev/null || true
      SSHD_PID=""
      printf '%s\n' unavailable > "$JOB_ROOT/access-status"
      RETRIES=$((RETRIES + 1))
    fi
  fi
  date -u +%FT%TZ > "$JOB_ROOT/heartbeat.tmp"
  mv "$JOB_ROOT/heartbeat.tmp" "$JOB_ROOT/heartbeat"
  # Failed access never releases the allocation or kills user workloads.
  DELAY=$((10 + RETRIES * 10))
  [ "$DELAY" -le 120 ] || DELAY=120
  sleep "$DELAY" &
  wait $! || true
done
