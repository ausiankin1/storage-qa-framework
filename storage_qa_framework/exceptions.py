"""Иерархия исключений фреймворка."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from storage_qa_framework.core.executor import CommandResult


class StorageQAError(Exception):
    """Базовый класс для всех ошибок фреймворка."""


class CommandError(StorageQAError):
    """Удалённая/локальная команда завершилась с ненулевым кодом там, где требовался успех."""

    def __init__(self, result: CommandResult, message: str | None = None) -> None:
        self.result = result
        detail = (result.stderr or result.stdout).strip()[-1500:]
        super().__init__(
            message
            or f"[{result.host}] command failed (rc={result.exit_code}, {result.duration_s:.1f}s): "
            f"{result.command}\n{detail}"
        )


class CommandTimeout(StorageQAError):
    """Команда не завершилась за отведённый таймаут."""


class ConnectionFailed(StorageQAError):
    """Не удалось установить SSH/WinRM/HTTP-сессию."""


class WaitTimeout(StorageQAError):
    """Ожидаемое условие не выполнилось вовремя."""


class CapabilityMissing(StorageQAError):
    """В окружении нет возможности ядра/ОС, нужной тесту (например, iscsi_tcp)."""


class AgentAPIError(StorageQAError):
    """storage-agent вернул неожиданный HTTP-статус."""

    def __init__(self, status: int, body: object, request_id: str | None = None) -> None:
        self.status = status
        self.body = body
        self.request_id = request_id
        super().__init__(f"storage-agent HTTP {status} (request_id={request_id}): {body}")


class DataIntegrityError(StorageQAError):
    """Несовпадение контрольной суммы / ошибка проверки fio - обнаружено повреждение данных."""
