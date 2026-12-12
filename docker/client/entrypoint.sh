#!/usr/bin/env bash
# Инициализация клиентского узла: уникальный IQN инициатора, iscsid, отчёт о возможностях.
set -uo pipefail

log() { printf '%s [client] %s\n' "$(date -Is)" "$*"; }

if [[ ! -s /etc/iscsi/initiatorname.iscsi ]] || grep -q GenerateName /etc/iscsi/initiatorname.iscsi; then
    echo "InitiatorName=iqn.2026-12.lab.storageqa:client-$(hostname)" > /etc/iscsi/initiatorname.iscsi
fi
# Обнаружение сбоев быстрее, чем по умолчанию в дистрибутиве: тесты восстановления
# становятся детерминированными (NOP-Out каждые 5 с, отказ от мёртвого соединения через 10 с,
# ввод-вывод держится в очереди 60 с, пока сессия восстанавливается).
sed -i \
    -e 's/^node.conn\[0\].timeo.noop_out_interval = .*/node.conn[0].timeo.noop_out_interval = 5/' \
    -e 's/^node.conn\[0\].timeo.noop_out_timeout = .*/node.conn[0].timeo.noop_out_timeout = 10/' \
    -e 's/^node.session.timeo.replacement_timeout = .*/node.session.timeo.replacement_timeout = 60/' \
    /etc/iscsi/iscsid.conf

for mod in iscsi_tcp ext4 xfs sch_netem; do modprobe "$mod" 2>/dev/null || true; done
if [[ -d /sys/module/iscsi_tcp ]] || grep -qw iscsi_tcp /proc/modules 2>/dev/null; then
    iscsid 2>/dev/null || /usr/sbin/iscsid || log "WARN: iscsid failed to start"
    log "iSCSI initiator: available"
else
    log "WARN: kernel module iscsi_tcp not available on this Docker host - iSCSI tests will be skipped"
fi
grep -qw nfs4 /proc/filesystems 2>/dev/null || modprobe nfs 2>/dev/null || \
    log "WARN: NFS client support missing in host kernel - NFS tests will be skipped"
tc qdisc show >/dev/null 2>&1 || log "WARN: tc not usable (need NET_ADMIN)"

touch /run/client-ready
log "client ready: $(hostname -I)"
exec "$@"
