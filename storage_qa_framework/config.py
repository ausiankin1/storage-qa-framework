"""Конфигурация прогона (опции CLI / переменные окружения) и профили порогов производительности."""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class PerfThresholds:
    min_randrw_iops: float
    max_randrw_p99_ms: float
    min_seq_write_mib_s: float
    max_seq_p99_ms: float
    fio_runtime_s: int
    max_fault_slowdown_factor: float


@dataclass(frozen=True)
class FrameworkConfig:
    target_host: str
    target_data_host: str
    ssh_user: str
    ssh_password: str | None
    ssh_key: str | None
    ssh_port: int
    client_host: str              # "local" = клиентские операции выполняются там же, где pytest
    agent_port: int
    s3_endpoint: str
    s3_access_key: str
    s3_secret_key: str
    artifacts_dir: Path
    perf_profile: str
    win_host: str | None
    win_user: str | None
    win_password: str | None

    @property
    def agent_url(self) -> str:
        return f"http://{self.target_host}:{self.agent_port}"

    @property
    def target_data_ip(self) -> str:
        return resolve(self.target_data_host)

    @property
    def target_mgmt_ip(self) -> str:
        return resolve(self.target_host)


def resolve(host: str) -> str:
    try:
        return socket.gethostbyname(host)
    except OSError:
        return host


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def load_thresholds(profile: str) -> PerfThresholds:
    text = resources.files("storage_qa_framework.resources").joinpath("thresholds.yaml").read_text()
    data: dict[str, Any] = yaml.safe_load(text)
    if profile not in data["profiles"]:
        raise ValueError(f"unknown perf profile '{profile}', choose from {sorted(data['profiles'])}")
    return PerfThresholds(**data["profiles"][profile])
