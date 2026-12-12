"""Проверка возможностей окружения.

Контейнерные стенды зависят от ядра *хоста* (iscsi_tcp, nfs, dm-raid,
sch_netem). Вместо падений с непонятными ошибками наборы тестов объявляют,
что им нужно, через ``@pytest.mark.requires("iscsi", "netem")`` и
пропускаются с точной причиной, если Docker-хост этого не обеспечивает.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, fields

from storage_qa_framework.core.executor import CommandExecutor

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Capabilities:
    iscsi: bool = False        # клиент: модуль iscsi_tcp + iscsid + iscsiadm
    nfs: bool = False          # клиент: nfs4 в ядре; цель: ganesha слушает порт
    fio: bool = False
    netem: bool = False        # клиент: tc + sch_netem
    iptables: bool = False
    tcpdump: bool = False
    kmsg: bool = False         # цель: можно писать метки в /dev/kmsg
    s3: bool = False

    def missing(self, *names: str) -> list[str]:
        return [n for n in names if not getattr(self, n)]

    def summary(self) -> str:
        return ", ".join(f"{f.name}={'yes' if getattr(self, f.name) else 'NO'}" for f in fields(self))


def probe(client: CommandExecutor, target: CommandExecutor, s3_reachable: bool = False) -> Capabilities:
    def ok(ex: CommandExecutor, cmd: str) -> bool:
        return ex.run(cmd, timeout=20).ok

    caps = Capabilities(
        iscsi=ok(client, "command -v iscsiadm && (test -d /sys/module/iscsi_tcp || modprobe iscsi_tcp) "
                         "&& pgrep -x iscsid"),
        nfs=ok(client, "grep -qw nfs4 /proc/filesystems || modprobe nfs") and ok(target, "ss -ltn | grep -q ':2049 '"),
        fio=ok(client, "command -v fio") and ok(target, "command -v fio"),
        netem=ok(client, "tc qdisc add dev lo root netem delay 1ms && tc qdisc del dev lo root"),
        iptables=ok(client, "iptables -w 5 -L OUTPUT -n"),
        tcpdump=ok(client, "command -v tcpdump"),
        kmsg=ok(target, "test -w /dev/kmsg"),
        s3=s3_reachable,
    )
    LOG.info("environment capabilities: %s", caps.summary())
    return caps
