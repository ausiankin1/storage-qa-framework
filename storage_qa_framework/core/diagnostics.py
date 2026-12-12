"""Диагностика падений: всё, что нужно инженеру для разбора без повторного прогона.

При падении теста сборщик собирает по каждому узлу:

* полный журнал SSH/локальных команд с начала теста
* историю запросов к API storage-agent (с request id) и хвост лога демона
* окно ``dmesg`` начиная с метки теста в логе ядра
* состояние хранилища: LVM (pvs/vgs/lvs/dmsetup), loop-устройства, tgt-таргеты,
  файлы блокировок, монтирования, lsblk
* состояние сети: адреса, маршруты, qdisc/фильтры, счётчики iptables,
  внутренности сокетов ``ss -tanpi``, счётчики повторных передач TCP, детали
  iSCSI-сессий, NFS mountstats; плюс pcap, снятые во время теста

Файлы складываются в ``<artifacts>/diagnostics/<test-id>/`` и прикладываются
к отчёту Allure, если активен ``allure-pytest``.
"""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.executor import CommandExecutor, LocalExecutor
from storage_qa_framework.core.ssh_client import KernelLog, ServiceManager, SSHClient

LOG = logging.getLogger(__name__)

try:  # необязательно
    import allure

    _ALLURE = True
except ImportError:  # pragma: no cover
    _ALLURE = False

TARGET_STATE_CMDS = (
    "pvs -o+pv_used", "vgs", "lvs -a -o+devices,lv_device_open", "dmsetup info -c", "losetup -l",
    "tgtadm --lld iscsi --op show --mode target", "ls -la /run/storage-agent/locks/",
    "for f in /run/storage-agent/locks/*.lock; do [ -f \"$f\" ] && echo \"$f: $(cat $f)\"; done; true",
    "cat /var/lib/storage-agent/state.json", "df -h", "lsblk", "mount | grep -E 'vg_storage|/mnt/qa|/exports'",
    "svc status storage-agent; svc status tgtd; svc status ganesha",
)
NETWORK_CMDS = (
    "ip -br addr", "ip route", "ip -s link", "tc -s qdisc show", "iptables -w 5 -L -n -v",
    "ss -tanpi", "cat /proc/net/snmp | grep -E '^Tcp'",
)
CLIENT_STORAGE_CMDS = ("iscsiadm -m session -P 3", "lsblk", "mount | grep -E '/mnt/qa|nfs'",
                       "grep -A30 'fstype nfs4' /proc/self/mountstats | head -60")


def _safe_name(nodeid: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", nodeid)[-150:]


class DiagnosticsCollector:
    def __init__(self, target: SSHClient, client: CommandExecutor, agent: AgentClient, artifacts_dir: Path) -> None:
        self.target = target
        self.client = client
        self.agent = agent
        self.root = artifacts_dir / "diagnostics"

    def _dump(self, ex: CommandExecutor, cmds: tuple[str, ...]) -> str:
        blocks = []
        for cmd in cmds:
            try:
                res = ex.run(cmd, timeout=30)
                blocks.append(f"$ {cmd}  (rc={res.exit_code})\n{res.stdout}{res.stderr}")
            except Exception as exc:  # noqa: BLE001 - diagnostics must never raise
                blocks.append(f"$ {cmd}\n<failed: {exc}>")
        return "\n\n".join(blocks)

    def collect(
        self,
        nodeid: str,
        started_at: float,
        kmsg_marker: str | None = None,
        pcaps: list[tuple[CommandExecutor, str]] | None = None,
        extra: dict[str, Callable[[], str]] | None = None,
    ) -> Path:
        out = self.root / _safe_name(nodeid)
        out.mkdir(parents=True, exist_ok=True)
        # Снимок журналов команд *до* запуска диагностических команд (иначе они его засорят).
        sections: dict[str, Callable[[], str]] = {
            "01_ssh_transcript_target.txt": lambda: "\n\n".join(
                r.format() for r in self.target.audit.since(started_at)),
            "02_transcript_client.txt": lambda: "\n\n".join(r.format() for r in self.client.audit.since(started_at)),
            "03_agent_api_history.txt": lambda: "\n".join(self.agent.history[-200:]),
        }
        rendered = {name: self._safe(fn) for name, fn in sections.items()}
        later: dict[str, Callable[[], str]] = {
            "10_target_dmesg.txt": lambda: (KernelLog(self.target).since(kmsg_marker).text() if kmsg_marker
                                            else KernelLog(self.target).dmesg()[-30000:]),
            "11_agent_log.txt": lambda: self.target.run("tail -n 400 /var/log/storage-agent/agent.log",
                                                        timeout=20).stdout,
            "12_agent_service.txt": lambda: ServiceManager(self.target).logs("storage-agent", 100),
            "20_target_storage_state.txt": lambda: self._dump(self.target, TARGET_STATE_CMDS),
            "21_agent_health_locks.txt": lambda: f"{self.agent.health(timeout=10).body}\n\n{self.agent.locks()}",
            "30_target_network.txt": lambda: self._dump(self.target, NETWORK_CMDS),
            "31_client_network.txt": lambda: self._dump(self.client, NETWORK_CMDS),
            "32_client_storage.txt": lambda: self._dump(self.client, CLIENT_STORAGE_CMDS),
            **(extra or {}),
        }
        rendered.update({name: self._safe(fn) for name, fn in later.items()})
        for name, text in rendered.items():
            (out / name).write_text(text, encoding="utf-8", errors="replace")
            if _ALLURE:
                allure.attach(text, name=name, attachment_type=allure.attachment_type.TEXT)
        self.attach_pcaps(out, pcaps or [])
        LOG.error("diagnostics for %s written to %s", nodeid, out)
        return out

    def attach_pcaps(self, out: Path, pcaps: list[tuple[CommandExecutor, str]]) -> None:
        for ex, remote in pcaps:
            self._fetch_pcap(ex, remote, out)

    def _fetch_pcap(self, ex: CommandExecutor, remote: str, out: Path) -> None:
        local = out / Path(remote).name
        try:
            if isinstance(ex, SSHClient):
                ex.download(remote, local)
            elif isinstance(ex, LocalExecutor):
                shutil.copy(remote, local)
            if _ALLURE and local.exists():
                allure.attach.file(str(local), name=local.name, extension="pcap")  # type: ignore[no-untyped-call]
        except Exception as exc:  # noqa: BLE001
            LOG.warning("could not fetch pcap %s: %s", remote, exc)

    @staticmethod
    def _safe(fn: Callable[[], str]) -> str:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
            return f"<collection failed: {type(exc).__name__}: {exc}>"
