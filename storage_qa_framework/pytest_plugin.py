"""Плагин PyTest: опции командной строки и логирование прогона для фреймворка тестирования СХД.

Загружается через ``-p storage_qa_framework.pytest_plugin`` (см. ``pyproject.toml``),
а не из ``tests/conftest.py``: опции, объявленные во вложенном conftest, неизвестны,
пока pytest предварительно разбирает аргументы, и это ломает вызовы вида
``pytest --artifacts-dir out`` из корня репозитория.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from storage_qa_framework.config import env


def pytest_addoption(parser: pytest.Parser) -> None:
    g = parser.getgroup("storage-qa", "Storage QA framework")
    g.addoption("--target-host", default=env("TARGET_HOST", "target-mgmt"),
                help="storage node management address (SSH + agent API)")
    g.addoption("--target-data-host", default=env("TARGET_DATA_HOST", "target-data"),
                help="storage node data-network address (iSCSI portal / NFS / S3)")
    g.addoption("--ssh-user", default=env("SSH_USER", "root"))
    g.addoption("--ssh-password", default=env("SSH_PASSWORD"))
    g.addoption("--ssh-key", default=env("SSH_KEY"), help="private key file for SSH auth")
    g.addoption("--ssh-port", type=int, default=int(env("SSH_PORT", "22") or 22))
    g.addoption("--client-host", default=env("CLIENT_HOST", "local"),
                help="initiator node; 'local' = the machine running pytest")
    g.addoption("--agent-port", type=int, default=8080)
    g.addoption("--s3-endpoint", default=env("S3_ENDPOINT", "http://s3-data:9000"))
    g.addoption("--s3-access-key", default=env("S3_ACCESS_KEY", "storageqa"))
    g.addoption("--s3-secret-key", default=env("S3_SECRET_KEY", "storageqa-secret"))
    g.addoption("--artifacts-dir", default=env("ARTIFACTS_DIR", "artifacts"))
    g.addoption("--perf-profile", default=env("PERF_PROFILE", "ci"), choices=("ci", "lab"))
    g.addoption("--win-host", default=env("WIN_HOST"), help="Windows initiator for windows-marked tests")
    g.addoption("--win-user", default=env("WIN_USER"))
    g.addoption("--win-password", default=env("WIN_PASSWORD"))
    g.addoption("--keep-volumes", action="store_true", help="do not delete test volumes (debugging)")
    g.addoption("--no-diagnostics", action="store_true", help="skip failure diagnostics collection")


def pytest_configure(config: pytest.Config) -> None:
    artifacts = Path(config.getoption("--artifacts-dir"))
    artifacts.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(artifacts / "framework.log")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)
    logging.getLogger("paramiko").setLevel(logging.WARNING)
