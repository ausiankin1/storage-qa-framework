"""Абстракция выполнения команд, общая для локального и удалённого (SSH) запуска.

Каждый помощник фреймворка для хранилища и сети работает через
:class:`CommandExecutor`, а не напрямую с ``subprocess`` или ``paramiko``.
Это даёт:

* один тип результата (:class:`CommandResult`) с единой семантикой ``check()``
* журнал всех команд по каждому хосту (прикладывается к упавшим тестам)
* исполнитель ``dry_run`` для unit-тестов построения команд без SUT
"""

from __future__ import annotations

import abc
import collections
import os
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field

from storage_qa_framework.exceptions import CommandError, CommandTimeout


@dataclass(frozen=True)
class CommandResult:
    """Результат выполнения одной команды."""

    command: str
    exit_code: int
    stdout: str
    stderr: str
    duration_s: float
    host: str
    started_at: float = field(default_factory=time.time)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    def check(self, message: str | None = None) -> CommandResult:
        """Бросает :class:`CommandError`, если команда завершилась неуспешно."""
        if not self.ok:
            raise CommandError(self, message)
        return self

    def lines(self) -> list[str]:
        return [line for line in self.stdout.splitlines() if line.strip()]

    def format(self) -> str:
        ts = time.strftime("%H:%M:%S", time.localtime(self.started_at))
        out = [f"[{ts}] {self.host}$ {self.command}", f"  -> rc={self.exit_code} ({self.duration_s:.2f}s)"]
        if self.stdout.strip():
            out.append("  stdout: " + self.stdout.strip()[-4000:].replace("\n", "\n          "))
        if self.stderr.strip():
            out.append("  stderr: " + self.stderr.strip()[-4000:].replace("\n", "\n          "))
        return "\n".join(out)


class CommandAuditLog:
    """Ограниченная потокобезопасная история выполненных команд (для диагностики)."""

    def __init__(self, maxlen: int = 500) -> None:
        self._items: collections.deque[CommandResult] = collections.deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def record(self, result: CommandResult) -> None:
        with self._lock:
            self._items.append(result)

    def since(self, timestamp: float) -> list[CommandResult]:
        with self._lock:
            return [r for r in self._items if r.started_at >= timestamp]

    def __iter__(self) -> Iterator[CommandResult]:
        with self._lock:
            return iter(list(self._items))

    def __len__(self) -> int:
        return len(self._items)


def quote(*parts: str) -> str:
    """Обёртка над shlex.join для безопасной сборки удалённых команд."""
    return shlex.join(parts)


class CommandExecutor(abc.ABC):
    """Интерфейс, который реализуют :class:`LocalExecutor` и ``SSHClient``."""

    host: str
    audit: CommandAuditLog

    @abc.abstractmethod
    def _execute(self, command: str, timeout: float | None, env: Mapping[str, str] | None) -> CommandResult:
        """Выполняет *command* через shell и возвращает результат (не бросает исключение при rc != 0)."""

    def run(
        self,
        command: str,
        *,
        timeout: float | None = 120.0,
        check: bool = False,
        sudo: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        if sudo:
            command = f"sudo -n sh -c {shlex.quote(command)}"
        result = self._execute(command, timeout, env)
        self.audit.record(result)
        return result.check() if check else result

    def run_background(self, command: str, *, log_file: str) -> int:
        """Запускает отсоединённый процесс и возвращает его PID. Вывод уходит в *log_file*."""
        wrapped = (
            f"nohup sh -c {shlex.quote(command)} > {shlex.quote(log_file)} 2>&1 < /dev/null & echo $!"
        )
        res = self.run(wrapped, timeout=30, check=True)
        return int(res.stdout.strip().splitlines()[-1])

    def is_running(self, pid: int) -> bool:
        return self.run(f"kill -0 {pid}", timeout=10).ok

    def kill(self, pid: int, signal: str = "TERM") -> None:
        self.run(f"kill -{signal} {pid} 2>/dev/null || true", timeout=10)

    def wait_pid(self, pid: int, timeout: float, poll: float = 0.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_running(pid):
                return True
            time.sleep(poll)
        return False

    def read_file(self, path: str) -> str:
        return self.run(f"cat {shlex.quote(path)}", check=True).stdout

    def write_file(self, path: str, content: str) -> None:
        self.run(f"printf %s {shlex.quote(content)} > {shlex.quote(path)}", check=True)

    def which(self, binary: str) -> bool:
        return self.run(f"command -v {shlex.quote(binary)}", timeout=10).ok

    def close(self) -> None:  # noqa: B027 - optional hook, no-op by default
        """Освобождает ресурсы транспорта (SSH-сессии и т. п.)."""


class LocalExecutor(CommandExecutor):
    """Выполняет команды на машине, где запущен pytest (клиентский узел)."""

    def __init__(self, host: str = "localhost") -> None:
        self.host = host
        self.audit = CommandAuditLog()

    def _execute(self, command: str, timeout: float | None, env: Mapping[str, str] | None) -> CommandResult:
        start_wall, start = time.time(), time.monotonic()
        full_env = {**os.environ, **(env or {})}
        try:
            proc = subprocess.run(
                ["/bin/sh", "-c", command],
                capture_output=True,
                text=True,
                timeout=timeout,
                env=full_env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            partial = CommandResult(command, -1, _decode(exc.stdout), _decode(exc.stderr),
                                    time.monotonic() - start, self.host, start_wall)
            self.audit.record(partial)
            raise CommandTimeout(f"[{self.host}] timeout after {timeout}s: {command}") from exc
        return CommandResult(command, proc.returncode, proc.stdout, proc.stderr,
                             time.monotonic() - start, self.host, start_wall)


class DryRunExecutor(CommandExecutor):
    """Записывает команды вместо выполнения; ответы задаются сценарием.

    Используется в unit-тестах, чтобы проверить, какие именно команды
    ``tc``/``iptables``/``fio`` выполнил бы фреймворк.
    """

    def __init__(
        self,
        host: str = "dry-run",
        responder: Callable[[str], tuple[int, str, str]] | None = None,
    ) -> None:
        self.host = host
        self.audit = CommandAuditLog()
        self.commands: list[str] = []
        self._responder = responder or (lambda _cmd: (0, "", ""))

    def _execute(self, command: str, timeout: float | None, env: Mapping[str, str] | None) -> CommandResult:
        self.commands.append(command)
        rc, out, err = self._responder(command)
        return CommandResult(command, rc, out, err, 0.0, self.host)


def _decode(data: bytes | str | None) -> str:
    if data is None:
        return ""
    return data.decode(errors="replace") if isinstance(data, bytes) else data
