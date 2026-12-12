"""Жизненный цикл тома: создание, изменение размера, удаление, права доступа, персистентность; пути данных NFS и S3."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable

import pytest

from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.object_storage import S3Client
from storage_qa_framework.core.ssh_client import ServiceManager, SSHClient
from storage_qa_framework.core.storage_manager import LinuxStorageOps, StorageManager, Volume
from storage_qa_framework.utils.retry import wait_until

MiB = 1024 * 1024
VolumeFactory = Callable[..., Volume]

pytestmark = pytest.mark.crud


# --------------------------------------------------------------------------- #
# Smoke: жив ли узел хранения и может ли он создавать тома?
# --------------------------------------------------------------------------- #


@pytest.mark.smoke
def test_agent_health_and_capacity(agent: AgentClient) -> None:
    health = agent.health().expect(200).json
    assert health["status"] == "ok", health
    assert health["iscsi_target"] == "up", health
    assert health["vg_free_bytes"] >= 512 * MiB, f"VG nearly full: {health}"
    metrics = agent.metrics()
    assert metrics["storage_agent_up"] == 1
    assert metrics["storage_agent_vg_free_bytes"] == pytest.approx(health["vg_free_bytes"], rel=0.05)


@pytest.mark.smoke
def test_storagectl_cli_matches_rest_api(target_ssh: SSHClient, agent: AgentClient) -> None:
    cli = json.loads(target_ssh.run("storagectl health", check=True).stdout)
    api = agent.health().expect(200).json
    assert cli["vg_name"] == api["vg_name"]
    assert cli["vg_size_bytes"] == api["vg_size_bytes"]


@pytest.mark.smoke
@pytest.mark.parametrize(
    ("fs", "size_mb"),
    [("ext4", 64), pytest.param("xfs", 320, marks=pytest.mark.regression), ("none", 32)],
)
def test_create_volume_provisions_lv_fs_and_iscsi_target(
    storage: StorageManager, agent: AgentClient, volume_factory: VolumeFactory, fs: str, size_mb: int
) -> None:
    vol = volume_factory(size_mb=size_mb, fs=fs)

    assert vol.size_mb == size_mb
    assert storage.lv_exists(vol.name), f"LV {vol.lv_path} missing on target"
    assert storage.lv_size_bytes(vol) == size_mb * MiB
    if fs != "none":
        assert storage.target_ops.fstype(vol.lv_path) == fs
    assert vol.iqn and storage.tgt_has_target(vol.iqn), "iSCSI target not published"
    assert vol.name in {v["name"] for v in agent.list_volumes()}


@pytest.mark.regression
def test_volume_without_export_is_not_published(storage: StorageManager, volume_factory: VolumeFactory) -> None:
    vol = volume_factory(size_mb=32, export="none")
    assert vol.iqn is None and vol.tid is None
    assert storage.lv_exists(vol.name)


# --------------------------------------------------------------------------- #
# Изменение размера
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.parametrize(("fs", "initial_mb", "new_mb"), [("ext4", 64, 128), ("xfs", 320, 416)])
def test_offline_resize_grows_block_device_and_filesystem(
    storage: StorageManager, volume_factory: VolumeFactory, fs: str, initial_mb: int, new_mb: int
) -> None:
    vol = volume_factory(size_mb=initial_mb, fs=fs)

    resized = storage.agent.resize_volume(vol.name, new_mb, grow_fs=True).expect(200).json

    assert resized["size_mb"] == new_mb
    assert storage.lv_size_bytes(vol) == new_mb * MiB
    assert not resized["locked"], "lock not released after successful resize"
    with storage.attach(vol, via="local") as av:
        assert av.mountpoint
        fs_size = storage.target_ops.df(av.mountpoint).size_bytes
    # накладные расходы метаданных зависят от ФС; размер должен явно превышать прежнюю ёмкость
    assert fs_size > initial_mb * MiB, f"filesystem not grown: {fs_size} bytes"


@pytest.mark.regression
@pytest.mark.requires("iscsi")
def test_online_resize_is_visible_to_iscsi_initiator(storage: StorageManager, volume_factory: VolumeFactory) -> None:
    """Увеличение простаивающего смонтированного LUN; инициатор делает rescan и расширяет ext4 онлайн."""
    vol = volume_factory(size_mb=64, fs="ext4")
    with storage.attach(vol, via="iscsi") as av:
        sha = storage.client_ops.write_test_file(av.path("before-resize.bin"), 8)
        storage.agent.resize_volume(vol.name, 128).expect(200)
        assert vol.iqn
        storage.iscsi.rescan(vol.iqn)
        wait_until(lambda: storage.client_ops.blockdev_size(av.device) == 128 * MiB, timeout=30,
                   description="initiator sees new LUN capacity")
        storage.initiator.run(f"resize2fs {av.device}", timeout=120, check=True)
        assert storage.client_ops.df(av.path()).size_bytes > 64 * MiB
        storage.client_ops.verify_checksum(av.path("before-resize.bin"), sha)


# --------------------------------------------------------------------------- #
# Удаление
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_delete_volume_removes_lv_target_and_state(storage: StorageManager, target_ssh: SSHClient) -> None:
    vol = storage.provision_volume(f"qa-del-{uuid.uuid4().hex[:6]}", 32)
    assert vol.iqn

    storage.agent.delete_volume(vol.name).expect(200)

    assert not storage.lv_exists(vol.name)
    assert not storage.tgt_has_target(vol.iqn)
    assert storage.agent.get_volume(vol.name).status == 404
    state = json.loads(target_ssh.read_file("/var/lib/storage-agent/state.json"))
    assert vol.name not in state["volumes"]


# --------------------------------------------------------------------------- #
# Права доступа / семантика файловой системы
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_filesystem_permissions_are_enforced(
    storage: StorageManager, volume_factory: VolumeFactory, access_path: str
) -> None:
    vol = volume_factory(size_mb=64)
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        ex = av.executor
        restricted = av.path("restricted")
        ex.run(f"mkdir {restricted} && chown 1001:1001 {restricted} && chmod 0750 {restricted}", check=True)

        assert ex.run(f"stat -c '%a %u %g' {restricted}", check=True).stdout.strip() == "750 1001 1001"

        other = ex.run(f"setpriv --reuid=65534 --regid=65534 --clear-groups touch {restricted}/denied")
        assert not other.ok and "Permission denied" in other.stderr, other.format()

        owner = ex.run(f"setpriv --reuid=1001 --regid=1001 --clear-groups touch {restricted}/allowed")
        assert owner.ok, owner.format()

        ex.run(f"mount -o remount,ro {av.mountpoint}", check=True)
        try:
            ro = ex.run(f"touch {av.path('ro-probe')}")
            assert not ro.ok and "Read-only file system" in ro.stderr, ro.format()
        finally:
            ex.run(f"mount -o remount,rw {av.mountpoint}", check=True)


# --------------------------------------------------------------------------- #
# Персистентность
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_data_and_metadata_persist_across_service_restarts(
    storage: StorageManager, agent: AgentClient, services: ServiceManager,
    volume_factory: VolumeFactory, access_path: str,
) -> None:
    vol = volume_factory(size_mb=64)
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        ops = LinuxStorageOps(av.executor)
        sha = ops.write_test_file(av.path("payload.bin"), 16)

    old_pid = services.main_pid("storage-agent")
    services.restart("tgtd")            # снимает все опубликованные таргеты
    services.restart("storage-agent")   # должен сверить state.json -> LVM + tgt
    wait_until(lambda: agent.health(timeout=5).status == 200, timeout=60, interval=1,
               description="agent healthy after restart", swallow=(Exception,))

    assert services.main_pid("storage-agent") not in (None, old_pid), "agent was not restarted"
    restored = storage.refresh(vol)
    assert restored.size_mb == vol.size_mb and restored.iqn == vol.iqn
    assert vol.iqn and storage.tgt_has_target(vol.iqn), "iSCSI target not re-published after restart"
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        LinuxStorageOps(av.executor).verify_checksum(av.path("payload.bin"), sha)


# --------------------------------------------------------------------------- #
# Пути данных NFS и S3
# --------------------------------------------------------------------------- #


@pytest.mark.smoke
@pytest.mark.requires("nfs")
def test_nfs_share_end_to_end_integrity(storage: StorageManager) -> None:
    """Запись на клиенте по NFSv4.1, проверка байтов на стороне сервера на исходном LV."""
    name = f"qa-{uuid.uuid4().hex[:8]}.bin"
    with storage.nfs_mounted() as mnt:
        sha = storage.client_ops.write_test_file(f"{mnt}/{name}", 8)
        storage.client_ops.sync_and_drop_caches()
        storage.client_ops.verify_checksum(f"{mnt}/{name}", sha)
        storage.target_ops.verify_checksum(f"/exports/share/{name}", sha)
        storage.initiator.run(f"rm -f {mnt}/{name}", check=True)


@pytest.mark.smoke
@pytest.mark.requires("s3")
def test_s3_object_roundtrip_integrity(s3: S3Client, s3_bucket: str) -> None:
    single = s3.put_random(s3_bucket, "single.bin", 5 * MiB)
    multipart = s3.upload_multipart(s3_bucket, "multipart.bin", 16 * MiB)

    assert s3.get_sha256(s3_bucket, "single.bin") == single
    assert s3.get_sha256(s3_bucket, "multipart.bin") == multipart
