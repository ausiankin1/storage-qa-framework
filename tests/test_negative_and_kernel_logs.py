"""Негативные сценарии (ENOSPC, неверные размеры блоков, плохой ввод API) и аудит логов ядра/демона."""

from __future__ import annotations

import errno
import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest

from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.capabilities import Capabilities
from storage_qa_framework.core.ssh_client import KernelLog, SSHClient
from storage_qa_framework.core.storage_manager import FioJob, LinuxStorageOps, StorageManager, Volume
from storage_qa_framework.utils.parsers import parse_fio_json

MiB = 1024 * 1024
VolumeFactory = Callable[..., Volume]

pytestmark = pytest.mark.negative

# Сообщения ядра, которые *ожидаемы*, пока другие наборы вносят сбои.
EXPECTED_KERNEL_NOISE = (
    r"detected conn error",            # потеря iSCSI-соединения в тестах разделения сети / флапа линка
    r"connection\d+:\d+: ping timeout",
    r"session\d+: session recovery timed out",
    r"nfs: server .* not responding",
    r"nfs: server .* OK",
)


# --------------------------------------------------------------------------- #
# ENOSPC
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_disk_full_returns_enospc_without_kernel_errors(
    storage: StorageManager, volume_factory: VolumeFactory, kernel_log: KernelLog, access_path: str,
) -> None:
    vol = volume_factory(size_mb=32, fs="ext4")
    marker = kernel_log.mark("enospc")
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        ops = LinuxStorageOps(av.executor)
        assert av.mountpoint

        fill = ops.fill_until_full(av.path("fill.bin"))
        assert not fill.ok, "filling the filesystem unexpectedly succeeded"
        assert "No space left on device" in fill.stderr, fill.format()
        assert ops.df(av.mountpoint).avail_bytes < MiB

        small = av.executor.run(f"dd if=/dev/urandom of={av.path('small.bin')} bs=4k count=1 conv=fsync")
        assert not small.ok and "No space left on device" in small.stderr, small.format()

        # Восстановление: после освобождения места файловая система снова доступна для записи.
        av.executor.run(f"rm -f {av.path('fill.bin')} && sync", check=True)
        sha = ops.write_test_file(av.path("after-recovery.bin"), 4)
        ops.verify_checksum(av.path("after-recovery.bin"), sha)

    fsck = storage.target.run(f"e2fsck -fn {vol.lv_path}", timeout=120)
    assert fsck.ok, f"filesystem inconsistent after ENOSPC:\n{fsck.format()}"
    errors = kernel_log.errors_since(marker)
    assert not errors, "kernel/daemon errors during ENOSPC:\n" + "\n".join(e.raw for e in errors)


# --------------------------------------------------------------------------- #
# Неверные размеры блоков
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.requires("fio")
@pytest.mark.parametrize("bs", ["3000", "513", "4097"])
def test_fio_direct_io_rejects_misaligned_block_size(
    storage: StorageManager, volume_factory: VolumeFactory, bs: str
) -> None:
    vol = volume_factory(size_mb=32, fs="none")
    res = storage.target_ops.run_fio_raw(
        FioJob(name=f"bad-bs-{bs}", rw="write", bs=bs, size="4M", filename=vol.lv_path, direct=True))
    output = res.stdout + res.stderr
    try:
        fio_errno = parse_fio_json(res.stdout).error
    except ValueError:
        fio_errno = None
    assert res.exit_code != 0 or fio_errno, f"fio accepted bs={bs} with O_DIRECT:\n{res.format()}"
    assert "Invalid argument" in output or fio_errno == errno.EINVAL, res.format()


@pytest.mark.regression
def test_dd_direct_io_rejects_unaligned_buffer(storage: StorageManager, volume_factory: VolumeFactory) -> None:
    vol = volume_factory(size_mb=32, fs="none")
    res = storage.target.run(f"dd if=/dev/zero of={vol.lv_path} bs=513 count=1 oflag=direct")
    assert not res.ok and "Invalid argument" in res.stderr, res.format()


@pytest.mark.regression
@pytest.mark.parametrize(("fstype", "block_size"), [("ext4", 3000), ("ext4", 128 * 1024), ("xfs", 3000)])
def test_mkfs_rejects_invalid_block_size(
    storage: StorageManager, volume_factory: VolumeFactory, fstype: str, block_size: int
) -> None:
    vol = volume_factory(size_mb=320, fs="none")
    res = storage.target_ops.mkfs(vol.lv_path, fstype, block_size=block_size)
    assert not res.ok, f"mkfs.{fstype} accepted block size {block_size}"
    assert storage.target_ops.fstype(vol.lv_path) == "", "device was formatted despite the error"


# --------------------------------------------------------------------------- #
# Валидация входных данных плоскости управления
# --------------------------------------------------------------------------- #

INVALID_CREATE_REQUESTS: list[Any] = [
    pytest.param({"name": "Bad_Name", "size_mb": 64}, 400, "validation_error", id="uppercase-name"),
    pytest.param({"name": "../etc", "size_mb": 64}, 400, "validation_error", id="path-traversal-name"),
    pytest.param({"name": "{n}", "size_mb": 0}, 400, "validation_error", id="zero-size"),
    pytest.param({"name": "{n}", "size_mb": -64}, 400, "validation_error", id="negative-size"),
    pytest.param({"name": "{n}", "size_mb": "64"}, 400, "validation_error", id="size-as-string"),
    pytest.param({"name": "{n}", "size_mb": True}, 400, "validation_error", id="size-as-bool"),
    pytest.param({"name": "{n}", "size_mb": 1_000_000}, 400, "validation_error", id="above-max"),
    pytest.param({"name": "{n}", "size_mb": 64, "fs": "ntfs"}, 400, "validation_error", id="unsupported-fs"),
    pytest.param({"name": "{n}", "size_mb": 64, "fs": "xfs"}, 400, "validation_error", id="xfs-too-small"),
    pytest.param({"name": "{n}", "size_mb": 64, "export": "fc"}, 400, "validation_error", id="bad-export"),
    pytest.param({"name": "{n}", "size_mb": 4000}, 507, "insufficient_storage", id="exceeds-vg-free"),
    pytest.param(b"{not-json", 400, "validation_error", id="malformed-json"),
    pytest.param(b"[1, 2]", 400, "validation_error", id="json-array-body"),
]


@pytest.mark.smoke
@pytest.mark.parametrize(("payload", "status", "error"), INVALID_CREATE_REQUESTS)
def test_agent_rejects_invalid_create_requests(
    storage: StorageManager, agent: AgentClient, payload: Any, status: int, error: str,
) -> None:
    name = f"qa-neg-{uuid.uuid4().hex[:6]}"
    if isinstance(payload, bytes):
        resp = agent.create_raw(raw_body=payload)
    else:
        body = {k: (name if v == "{n}" else v) for k, v in payload.items()}
        resp = agent.create_raw(body)

    assert resp.status == status, resp
    assert resp.json["error"] == error and resp.request_id
    assert not storage.lv_exists(name), "rejected request still created an LV"
    assert name not in agent.locks(), "rejected request leaked a lock"


@pytest.mark.regression
def test_duplicate_volume_name_conflicts(agent: AgentClient, volume_factory: VolumeFactory) -> None:
    vol = volume_factory(size_mb=32)
    resp = agent.create_volume(vol.name, 32)
    assert resp.status == 409 and resp.json["error"] == "conflict"


@pytest.mark.regression
def test_operations_on_unknown_volume_return_404(agent: AgentClient) -> None:
    ghost = f"qa-ghost-{uuid.uuid4().hex[:6]}"
    assert agent.get_volume(ghost).status == 404
    assert agent.resize_volume(ghost, 128).status == 404
    assert agent.delete_volume(ghost).status == 404


@pytest.mark.regression
@pytest.mark.parametrize("new_size", [32, 16, "big", 1_000_000], ids=["same", "shrink", "string", "above-max"])
def test_invalid_resize_is_rejected_and_volume_unchanged(
    storage: StorageManager, agent: AgentClient, volume_factory: VolumeFactory, new_size: Any,
) -> None:
    vol = volume_factory(size_mb=32)
    resp = agent.resize_volume(vol.name, new_size)
    assert resp.status == 400, resp
    assert storage.lv_size_bytes(vol) == 32 * MiB
    after = storage.refresh(vol)
    assert after.size_mb == 32 and not after.locked


@pytest.mark.regression
@pytest.mark.requires("iscsi")
def test_delete_refused_while_initiator_logged_in(
    storage: StorageManager, agent: AgentClient, volume_factory: VolumeFactory,
) -> None:
    vol = volume_factory(size_mb=32, fs="none")
    with storage.attach(vol, via="iscsi", mount=False):
        resp = agent.delete_volume(vol.name)
        assert resp.status == 409, resp
        assert storage.lv_exists(vol.name)
    assert not storage.refresh(vol).locked


# --------------------------------------------------------------------------- #
# Проверка логов демона и ядра
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_rejected_requests_are_logged_with_request_id(
    agent: AgentClient, target_ssh: SSHClient, kernel_log: KernelLog, caps: Capabilities,
) -> None:
    marker = kernel_log.mark("agent-log-correlation")
    resp = agent.create_raw({"name": "INVALID!", "size_mb": 64})
    assert resp.status == 400

    log = target_ssh.run(f"grep -F 'request_id={resp.request_id}' /var/log/storage-agent/agent.log", timeout=15)
    assert log.ok, f"request {resp.request_id} not found in agent log"
    assert "WARNING" in log.stdout and "validation_error" in log.stdout

    if caps.kmsg:  # демон дублирует WARN и выше в кольцевой буфер ядра
        window = kernel_log.since(marker)
        assert any(resp.request_id in e.message for e in window.entries), window.text()[-2000:]


@pytest.mark.regression
def test_agent_metrics_count_failed_operations(agent: AgentClient) -> None:
    def failures() -> float:
        return agent.metrics().get('storage_agent_operations_total{op="create",outcome="error"}', 0.0)

    before = failures()
    agent.create_volume("qa-metrics-bad", 0)
    assert failures() == before + 1


@pytest.mark.regression
@pytest.mark.order_last
def test_no_unexpected_kernel_errors_since_session_start(
    kernel_log: KernelLog, session_kmsg_marker: str, target_ssh: SSHClient,
) -> None:
    """Аудит всего прогона: нет ошибок ввода-вывода, повреждений ФС, зависших задач и ERROR демона."""
    errors = kernel_log.errors_since(session_kmsg_marker, allow=EXPECTED_KERNEL_NOISE)
    agent_errors = target_ssh.run("grep -c ' ERROR ' /var/log/storage-agent/agent.log || true").stdout.strip()
    report = {"kernel_errors": [e.raw for e in errors], "agent_error_lines_total": agent_errors}
    assert not errors, "unexpected kernel/daemon errors during the run:\n" + json.dumps(report, indent=2)
