"""Путь Windows-инициатора (запускается только с --win-host; логика адаптера покрыта unit-тестами с моком).

Показывает, что тот же LUN, созданный плоскостью управления на стороне Linux,
используется Windows-клиентом через PowerShell Remoting с теми же проверками
целостности (записанный SHA-256 == прочитанный SHA-256).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from storage_qa_framework.config import FrameworkConfig
from storage_qa_framework.core.storage_manager import Volume
from storage_qa_framework.core.win_client_adapter import WindowsClientAdapter, WinRMTransport

pytestmark = [pytest.mark.windows, pytest.mark.regression]


@pytest.fixture(scope="module")
def win_client(framework_config: FrameworkConfig) -> WindowsClientAdapter:
    cfg = framework_config
    if not cfg.win_host:
        pytest.skip("no Windows initiator configured (--win-host)")
    return WindowsClientAdapter(WinRMTransport(cfg.win_host, cfg.win_user or "", cfg.win_password or ""))


@pytest.fixture
def win_lun(volume_factory: Callable[..., Volume], win_client: WindowsClientAdapter,
            framework_config: FrameworkConfig) -> Iterator[tuple[Volume, str]]:
    vol = volume_factory(size_mb=256, fs="none")
    assert vol.iqn
    device = win_client.iscsi_login(framework_config.target_data_ip, vol.iqn)
    yield vol, device
    win_client.iscsi_logout(framework_config.target_data_ip, vol.iqn)


def test_windows_iscsi_ntfs_write_read_integrity(win_client: WindowsClientAdapter,
                                                 win_lun: tuple[Volume, str]) -> None:
    vol, _ = win_lun
    disk = win_client.disk_for_target(vol.iqn or "")
    assert disk is not None
    assert win_client.format_disk(disk.number, "S")["HealthStatus"] == "Healthy"
    sha = win_client.write_test_file(r"S:\qa-payload.bin", 32)
    assert win_client.checksum(r"S:\qa-payload.bin") == sha
