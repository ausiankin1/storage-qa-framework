"""Адаптер Windows-инициатора, проверяемый на эмуляторе командлетов PowerShell."""

from __future__ import annotations

import pytest

from storage_qa_framework.core.storage_manager import StorageInitiator
from storage_qa_framework.core.win_client_adapter import MockPowerShellTransport, WindowsClientAdapter, ps_quote
from storage_qa_framework.exceptions import CommandError

IQN = "iqn.2026-12.lab.storageqa:qa-win-1"


@pytest.fixture
def adapter() -> WindowsClientAdapter:
    return WindowsClientAdapter(MockPowerShellTransport(portal_targets=(IQN,)))


def test_adapter_implements_cross_platform_contract(adapter: WindowsClientAdapter) -> None:
    assert isinstance(adapter, StorageInitiator)


def test_iscsi_login_format_write_and_hash(adapter: WindowsClientAdapter) -> None:
    device = adapter.iscsi_login("172.31.0.10", IQN)
    assert device == "PhysicalDrive1"
    disk = adapter.disk_for_target(IQN)
    assert disk and disk.is_offline and disk.partition_style == "RAW"

    vol = adapter.format_disk(disk.number, "S")
    assert vol == {"DriveLetter": "S", "FileSystem": "NTFS", "HealthStatus": "Healthy"}

    sha = adapter.write_test_file(r"S:\payload.bin", 2)
    assert adapter.checksum(r"S:\payload.bin") == sha and len(sha) == 64

    adapter.iscsi_logout("172.31.0.10", IQN)
    assert adapter.list_disks() == []


def test_unknown_target_raises(adapter: WindowsClientAdapter) -> None:
    with pytest.raises(CommandError, match="target name is not found"):
        adapter.iscsi_login("172.31.0.10", "iqn.2026-12.lab.storageqa:missing")


def test_smb_mapping_and_quoting(adapter: WindowsClientAdapter) -> None:
    adapter.smb_map(r"\\filer\share", "Z", user="lab\\qa", password="it's")
    transport = adapter.t
    assert isinstance(transport, MockPowerShellTransport)
    assert transport.state.smb == {"Z": r"\\filer\share"}
    assert "-Password 'it''s'" in transport.scripts[-1]
    adapter.smb_unmap("Z")
    assert transport.state.smb == {}
    assert ps_quote("a'b") == "'a''b'"
