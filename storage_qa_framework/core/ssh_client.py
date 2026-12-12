"""Удалённое выполнение на Linux по SSH (paramiko).

Содержит:

* :class:`SSHClient` - :class:`CommandExecutor` с повторами подключения,
  таймаутами на команду, которые не зависают на застрявших каналах,
  передачей файлов по SFTP и полным журналом команд.
* :class:`ServiceManager` - start/stop/restart/status демонов через
  ``systemctl``, если на узле systemd, или через супервизор ``svc`` внутри
  контейнеров (один API для ВМ, железа и контейнеров).
* :class:`KernelLog` - окна ``dmesg`` по меткам: перед шагом теста в
  ``/dev/kmsg`` пишется уникальная метка, а читается только то, что ядро
  (и демон хранилища) записали после неё.
"""

from __future__ import annotations

import logging
import re
import shlex
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import paramiko

from storage_qa_framework.core.executor import CommandAuditLog, CommandExecutor, CommandResult
from storage_qa_framework.exceptions import CommandTimeout, ConnectionFailed
from storage_qa_framework.utils.parsers import DmesgEntry, parse_dmesg

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SSHConfig:
    host: str
    user: str = "root"
    password: str | None = None
    key_filename: str | None = None
    port: int = 22
    connect_timeout: float = 10.0
    connect_retries: int = 10
    retry_delay: float = 3.0
    keepalive_s: int = 15


class SSHClient(CommandExecutor):
    """Обёртка над paramiko, реализующая интерфейс исполнителя фреймворка."""

    def __init__(self, config: SSHConfig) -> None:
        self.config = config
        self.host = config.host
        self.audit = CommandAuditLog()
        self._client: paramiko.SSHClient | None = None

    # -- подключение ----------------------------------------------------------
    def connect(self) -> SSHClient:
        last_error: Exception | None = None
        for attempt in range(1, self.config.connect_retries + 1):
            client = paramiko.SSHClient()
            # Лабораторный SUT генерирует новые ключи хоста при каждой сборке; их закрепление сломало бы CI.
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # noqa: S507
            try:
                client.connect(
                    hostname=self.config.host,
                    port=self.config.port,
                    username=self.config.user,
                    password=self.config.password,
                    key_filename=self.config.key_filename,
                    timeout=self.config.connect_timeout,
                    banner_timeout=self.config.connect_timeout,
                    auth_timeout=self.config.connect_timeout,
                    look_for_keys=self.config.key_filename is None and self.config.password is None,
                    allow_agent=False,
                )
                transport = client.get_transport()
                if transport is not None:
                    transport.set_keepalive(self.config.keepalive_s)
                self._client = client
                LOG.info("SSH connected to %s@%s:%d (attempt %d)", self.config.user, self.config.host,
                         self.config.port, attempt)
                return self
            except (TimeoutError, paramiko.SSHException, OSError) as exc:
                last_error = exc
                client.close()
                LOG.warning("SSH connect to %s failed (attempt %d/%d): %s", self.config.host, attempt,
                            self.config.connect_retries, exc)
                time.sleep(self.config.retry_delay)
        raise ConnectionFailed(f"cannot SSH to {self.config.host}:{self.config.port}: {last_error}")

    @property
    def connected(self) -> bool:
        transport = self._client.get_transport() if self._client else None
        return bool(transport and transport.is_active())

    def _ensure_connected(self) -> paramiko.SSHClient:
        if not self.connected:
            LOG.info("SSH session to %s is down - reconnecting", self.host)
            self.connect()
        assert self._client is not None
        return self._client

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None

    def __enter__(self) -> SSHClient:
        return self.connect()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- выполнение -----------------------------------------------------------
    def _execute(self, command: str, timeout: float | None, env: Mapping[str, str] | None) -> CommandResult:
        client = self._ensure_connected()
        transport = client.get_transport()
        assert transport is not None
        if env:
            exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
            command_line = f"export {exports}; {command}"
        else:
            command_line = command
        start_wall, start = time.time(), time.monotonic()
        channel = transport.open_session(timeout=self.config.connect_timeout)
        channel.settimeout(1.0)
        channel.exec_command(command_line)
        out_chunks: list[bytes] = []
        err_chunks: list[bytes] = []
        deadline = None if timeout is None else start + timeout
        try:
            while True:
                drained = False
                while channel.recv_ready():
                    out_chunks.append(channel.recv(65536))
                    drained = True
                while channel.recv_stderr_ready():
                    err_chunks.append(channel.recv_stderr(65536))
                    drained = True
                if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
                    break
                if deadline is not None and time.monotonic() > deadline:
                    partial = CommandResult(command, -1, _join(out_chunks), _join(err_chunks),
                                            time.monotonic() - start, self.host, start_wall)
                    self.audit.record(partial)
                    raise CommandTimeout(f"[{self.host}] timeout after {timeout}s: {command}")
                if not drained:
                    time.sleep(0.02)
            exit_code = channel.recv_exit_status()
        finally:
            channel.close()
        return CommandResult(command, exit_code, _join(out_chunks), _join(err_chunks),
                             time.monotonic() - start, self.host, start_wall)

    # -- передача файлов ---------------------------------------------------------
    def upload(self, local: str | Path, remote: str) -> None:
        with self._ensure_connected().open_sftp() as sftp:
            sftp.put(str(local), remote)

    def download(self, remote: str, local: str | Path) -> None:
        Path(local).parent.mkdir(parents=True, exist_ok=True)
        with self._ensure_connected().open_sftp() as sftp:
            sftp.get(remote, str(local))

    # -- удобные обёртки ----------------------------------------------------------
    def kernel_log(self) -> KernelLog:
        return KernelLog(self)

    def services(self) -> ServiceManager:
        return ServiceManager(self)


def _join(chunks: Iterable[bytes]) -> str:
    return b"".join(chunks).decode(errors="replace")


# =============================================================================
# Управление сервисами (systemd или svc как запасной вариант)
# =============================================================================


class ServiceManager:
    """Единое управление демонами на узлах с systemd и без него (контейнеры)."""

    def __init__(self, executor: CommandExecutor) -> None:
        self.ex = executor
        self._systemd: bool | None = None

    @property
    def systemd(self) -> bool:
        if self._systemd is None:
            self._systemd = self.ex.run("test -d /run/systemd/system && command -v systemctl", timeout=10).ok
        return self._systemd

    def _ctl(self, action: str, name: str, timeout: float = 90) -> CommandResult:
        cmd = f"systemctl {action} {shlex.quote(name)}" if self.systemd else f"svc {action} {shlex.quote(name)}"
        return self.ex.run(cmd, timeout=timeout)

    def start(self, name: str) -> None:
        self._ctl("start", name).check()

    def stop(self, name: str) -> None:
        self._ctl("stop", name).check()

    def restart(self, name: str) -> None:
        self._ctl("restart", name).check()

    def is_active(self, name: str) -> bool:
        return self._ctl("is-active" if self.systemd else "status", name, timeout=15).ok

    def main_pid(self, name: str) -> int | None:
        if self.systemd:
            res = self.ex.run(f"systemctl show -p MainPID --value {shlex.quote(name)}", timeout=15)
        else:
            res = self.ex.run(f"svc pid {shlex.quote(name)}", timeout=15)
        try:
            pid = int(res.stdout.strip())
        except ValueError:
            return None
        return pid or None

    def logs(self, name: str, lines: int = 200, since: str | None = None) -> str:
        """journalctl на узлах с systemd, иначе файл лога сервиса."""
        if self.systemd:
            since_arg = f"--since {shlex.quote(since)}" if since else ""
            return self.ex.run(f"journalctl -u {shlex.quote(name)} -n {lines} --no-pager {since_arg}",
                               timeout=30).stdout
        return self.ex.run(f"svc logs {shlex.quote(name)} {lines}", timeout=30).stdout


# =============================================================================
# Окна лога ядра (dmesg)
# =============================================================================

# Шаблоны, указывающие на реальные проблемы хранилища/ядра.
DEFAULT_KERNEL_ERROR_PATTERNS: tuple[str, ...] = (
    r"I/O error",
    r"blk_update_request",
    r"Buffer I/O error",
    r"EXT4-fs error",
    r"EXT4-fs \(.*\): (?:Remounting filesystem read-only|ext4_journal_check_start)",
    r"XFS \(.*\): (?:Corruption|metadata I/O error|Filesystem has been shut down)",
    r"device-mapper: .*error",
    r"BUG:",
    r"Oops",
    r"Call Trace",
    r"blocked for more than \d+ seconds",
    r"storage-agent\[\d+\]: (?:ERROR|CRITICAL)",
)


@dataclass
class DmesgWindow:
    """Строки лога ядра, выведенные после уникальной метки."""

    marker: str
    entries: list[DmesgEntry] = field(default_factory=list)

    def matching(self, patterns: Iterable[str], allow: Iterable[str] = ()) -> list[DmesgEntry]:
        rx = re.compile("|".join(f"(?:{p})" for p in patterns))
        allow_list = list(allow)
        allow_rx = re.compile("|".join(f"(?:{p})" for p in allow_list)) if allow_list else None
        return [e for e in self.entries if rx.search(e.message) and not (allow_rx and allow_rx.search(e.message))]

    def text(self) -> str:
        return "\n".join(e.raw for e in self.entries)


class KernelLog:
    """Читает кольцевой буфер ядра относительно вставленных меток."""

    def __init__(self, executor: CommandExecutor) -> None:
        self.ex = executor

    def mark(self, label: str = "") -> str:
        marker = f"STORAGE-QA-MARK {uuid.uuid4().hex[:12]} {label}".strip()
        res = self.ex.run(f"echo {shlex.quote('<5>' + marker)} > /dev/kmsg", timeout=10)
        if not res.ok:
            LOG.warning("cannot write /dev/kmsg on %s (%s) - dmesg windows will cover the whole buffer",
                        self.ex.host, res.stderr.strip())
        return marker

    def dmesg(self, levels: str | None = None) -> str:
        level_arg = f"--level={levels}" if levels else ""
        return self.ex.run(f"dmesg --time-format=iso {level_arg} 2>/dev/null || dmesg", timeout=30).stdout

    def since(self, marker: str) -> DmesgWindow:
        raw = self.dmesg()
        lines = raw.splitlines()
        idx = max((i for i, line in enumerate(lines) if marker in line), default=-1)
        return DmesgWindow(marker=marker, entries=parse_dmesg("\n".join(lines[idx + 1 :])))

    def errors_since(
        self,
        marker: str,
        patterns: Iterable[str] = DEFAULT_KERNEL_ERROR_PATTERNS,
        allow: Iterable[str] = (),
    ) -> list[DmesgEntry]:
        return self.since(marker).matching(patterns, allow)
