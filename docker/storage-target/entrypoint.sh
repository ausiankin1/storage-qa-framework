#!/usr/bin/env bash
# PID 1 целевого узла: поднимает сервисы в порядке зависимостей и ждёт.
# SIGTERM (docker stop / compose down) освобождает loop-устройства и dm-таблицы.
set -Eeuo pipefail

log() { printf '%s [entrypoint] %s\n' "$(date -Is)" "$*"; }

shutdown() {
    log "SIGTERM received - tearing down storage stack"
    /usr/local/sbin/teardown_storage.sh || true
    /usr/local/sbin/svc stop sshd || true
    exit 0
}
trap shutdown TERM INT

# --- учётные данные (только для стенда; переопределяются через .env) ----------
echo "root:${SSH_PASSWORD:-storageqa}" | chpasswd
mkdir -p /root/.ssh && chmod 700 /root/.ssh
if [[ -n "${SSH_AUTHORIZED_KEY:-}" ]]; then
    echo "$SSH_AUTHORIZED_KEY" > /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
fi
ssh-keygen -A >/dev/null

# --- сохраняем настройки демонов для перезапуска по SSH ----------------------
env | grep -E '^(AGENT_|VG_NAME|IQN_PREFIX|ISCSI_ENABLED|QUIESCE_|MIN_VOLUME_MB|MAX_VOLUME_MB|STORAGE_AGENT_)' \
    > /etc/storage-agent/agent.env || true

svc start sshd
svc start tgtd
setup_lvm_iscsi.sh
svc start rpcbind || log "WARN: rpcbind failed (NFSv4-only mode still works)"
if [[ "${NFS_ENABLED:-1}" == 1 ]]; then
    svc start ganesha || log "WARN: NFS-Ganesha failed to start, NFS tests will be skipped"
fi
svc start storage-agent

log "storage target ready: $(hostname -I)"
# PID 1 остаётся живым и реагирует на сигналы.
while true; do sleep 3600 & wait $!; done
