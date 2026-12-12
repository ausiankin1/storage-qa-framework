"""REST-клиент плоскости управления storage-agent.

Методы возвращают :class:`ApiResponse`, а не бросают исключение на 4xx/5xx,
чтобы негативные тесты могли проверять коды ответа; позитивные сценарии
вызывают ``.expect(201)`` и громко падают с request id для корреляции логов.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

import requests

from storage_qa_framework.exceptions import AgentAPIError
from storage_qa_framework.utils.parsers import parse_prometheus

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class ApiResponse:
    status: int
    body: Any
    request_id: str
    elapsed_s: float

    def expect(self, *statuses: int) -> ApiResponse:
        if self.status not in statuses:
            raise AgentAPIError(self.status, self.body, self.request_id)
        return self

    @property
    def json(self) -> dict[str, Any]:
        if not isinstance(self.body, dict):
            raise AgentAPIError(self.status, self.body, self.request_id)
        return self.body


class AgentClient:
    def __init__(self, base_url: str, timeout: float = 120.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.history: list[str] = []  # для диагностики

    def _request(self, method: str, path: str, *, json_body: Any = None, timeout: float | None = None,
                 raw_body: bytes | None = None) -> ApiResponse:
        request_id = uuid.uuid4().hex[:12]
        headers = {"X-Request-ID": request_id}
        if raw_body is not None:
            headers["Content-Type"] = "application/json"
        resp = self.session.request(
            method,
            f"{self.base_url}{path}",
            json=json_body if raw_body is None else None,
            data=raw_body,
            headers=headers,
            timeout=timeout or self.timeout,
        )
        try:
            body: Any = resp.json()
        except ValueError:
            body = resp.text
        line = f"{method} {path} -> {resp.status_code} ({resp.elapsed.total_seconds():.2f}s) request_id={request_id}"
        self.history.append(line)
        LOG.info("agent %s", line)
        return ApiResponse(resp.status_code, body, resp.headers.get("X-Request-ID", request_id),
                           resp.elapsed.total_seconds())

    # -- эндпоинты ------------------------------------------------------------
    def health(self, timeout: float | None = None) -> ApiResponse:
        return self._request("GET", "/health", timeout=timeout)

    def metrics(self) -> dict[str, float]:
        resp = self._request("GET", "/metrics").expect(200)
        return parse_prometheus(str(resp.body))

    def locks(self) -> dict[str, Any]:
        return self._request("GET", "/v1/locks").expect(200).json

    def list_volumes(self) -> list[dict[str, Any]]:
        body = self._request("GET", "/v1/volumes").expect(200).body
        assert isinstance(body, list)
        return body

    def get_volume(self, name: str) -> ApiResponse:
        return self._request("GET", f"/v1/volumes/{name}")

    def create_volume(self, name: str, size_mb: Any, fs: str = "ext4", export: str = "iscsi",
                      timeout: float | None = None) -> ApiResponse:
        return self._request("POST", "/v1/volumes",
                             json_body={"name": name, "size_mb": size_mb, "fs": fs, "export": export},
                             timeout=timeout)

    def create_raw(self, payload: Any = None, raw_body: bytes | None = None) -> ApiResponse:
        """Создание без валидации для негативных тестов (битый JSON, неверные типы)."""
        return self._request("POST", "/v1/volumes", json_body=payload, raw_body=raw_body)

    def resize_volume(self, name: str, size_mb: Any, grow_fs: bool = False,
                      timeout: float | None = None) -> ApiResponse:
        return self._request("POST", f"/v1/volumes/{name}/resize",
                             json_body={"size_mb": size_mb, "grow_fs": grow_fs}, timeout=timeout)

    def delete_volume(self, name: str, timeout: float | None = None) -> ApiResponse:
        return self._request("DELETE", f"/v1/volumes/{name}", timeout=timeout)
