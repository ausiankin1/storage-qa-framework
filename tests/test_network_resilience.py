"""Устойчивость пути данных при сетевых сбоях OSI L2-L4 (tc/netem, iptables, ip link).

Каждый сбой ограничен сетью данных (или одним TCP-портом), поэтому
плоскость управления SSH / API остаётся здоровой, и каждый тест проверяет,
что сбой *действительно сработал* (повторные передачи TCP, потери netem,
зависший ввод-вывод) - тест устойчивости, молча прошедший без сбоя, даёт
ложно-зелёный результат.
"""

from __future__ import annotations

import time
from collections.abc import Callable

import pytest
import requests

from storage_qa_framework.config import FrameworkConfig, PerfThresholds, resolve
from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.network_fault_injector import NetemSpec, NetworkFaultInjector, TrafficSelector
from storage_qa_framework.core.object_storage import S3Client
from storage_qa_framework.core.storage_manager import FioJob, StorageManager, Volume, unique_name
from storage_qa_framework.utils.retry import wait_until

MiB = 1024 * 1024
ISCSI_PORT, NFS_PORT, S3_PORT, AGENT_PORT = 3260, 2049, 9000, 8080
VolumeFactory = Callable[..., Volume]

pytestmark = [pytest.mark.fault_injection, pytest.mark.requires("netem", "iptables")]


def _iscsi_selector(cfg: FrameworkConfig) -> TrafficSelector:
    return TrafficSelector(dst_ip=cfg.target_data_ip, dst_port=ISCSI_PORT)


# --------------------------------------------------------------------------- #
# L3: потеря пакетов / задержка / джиттер
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.requires("iscsi", "fio")
def test_iscsi_write_integrity_under_15pct_packet_loss(
    storage: StorageManager, volume_factory: VolumeFactory, fault_injector: NetworkFaultInjector,
    framework_config: FrameworkConfig, data_iface: str,
) -> None:
    vol = volume_factory(size_mb=256, fs="none")
    with storage.attach(vol, via="iscsi", mount=False) as av:
        job = FioJob(name="iscsi-loss", rw="randwrite", bs="64k", size="48M", iodepth=8,
                     filename=av.device, verify="sha256")
        with fault_injector.tcp_delta() as tcp, \
                fault_injector.packet_loss(15, _iscsi_selector(framework_config), correlation_pct=25):
            result = storage.client_ops.run_fio(job, timeout=600)
            netem = [q for q in fault_injector.qdisc_stats(data_iface) if q.kind == "netem"]

        assert result.ok, "data corruption or I/O error under packet loss"
        assert netem and netem[0].dropped > 0, f"netem dropped nothing - fault not effective: {netem}"
        assert tcp.delta.retrans_segs > 0, f"no TCP retransmissions observed: {tcp.delta}"
        assert vol.iqn
        assert storage.iscsi.session_detail(vol.iqn).get("session_state") == "LOGGED_IN"


@pytest.mark.regression
@pytest.mark.requires("nfs")
def test_nfs_integrity_under_latency_and_jitter(
    storage: StorageManager, fault_injector: NetworkFaultInjector, framework_config: FrameworkConfig,
    thresholds: PerfThresholds,
) -> None:
    ops = storage.client_ops
    selector = TrafficSelector(dst_ip=framework_config.target_data_ip, dst_port=NFS_PORT)
    with storage.nfs_mounted() as mnt:
        t0 = time.monotonic()
        ops.write_test_file(f"{mnt}/baseline.bin", 16)
        baseline_s = time.monotonic() - t0

        with fault_injector.netem(NetemSpec(delay_ms=150, jitter_ms=40, delay_correlation_pct=25), selector):
            t0 = time.monotonic()
            sha = ops.write_test_file(f"{mnt}/degraded.bin", 16)
            ops.sync_and_drop_caches()
            ops.verify_checksum(f"{mnt}/degraded.bin", sha)
            degraded_s = time.monotonic() - t0

        storage.target_ops.verify_checksum("/exports/share/degraded.bin", sha)
        storage.initiator.run(f"rm -f {mnt}/baseline.bin {mnt}/degraded.bin")

    assert degraded_s > baseline_s, "latency injection had no measurable effect"
    budget_s = max(baseline_s, 2.0) * thresholds.max_fault_slowdown_factor
    assert degraded_s <= budget_s, (
        f"NFS degraded disproportionately: {degraded_s:.1f}s vs baseline {baseline_s:.1f}s (budget {budget_s:.0f}s)")


@pytest.mark.regression
@pytest.mark.requires("s3")
def test_s3_multipart_integrity_under_packet_loss(
    s3: S3Client, s3_bucket: str, fault_injector: NetworkFaultInjector,
) -> None:
    selector = TrafficSelector(dst_ip=resolve("s3-data"), dst_port=S3_PORT)
    with fault_injector.tcp_delta() as tcp, fault_injector.packet_loss(10, selector):
        sha = s3.upload_multipart(s3_bucket, "lossy.bin", 24 * MiB)
        assert s3.get_sha256(s3_bucket, "lossy.bin") == sha
    assert tcp.delta.retrans_segs > 0, "no retransmissions - fault not effective"


# --------------------------------------------------------------------------- #
# L2 / L3: флап линка и разделение сети с восстановлением сессии
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.requires("iscsi", "fio")
@pytest.mark.parametrize("fault", ["partition", "link_flap"])
def test_iscsi_session_recovers_after_brief_outage(
    storage: StorageManager, volume_factory: VolumeFactory, fault_injector: NetworkFaultInjector,
    framework_config: FrameworkConfig, data_iface: str, fault: str,
    record_property: Callable[[str, object], None],
) -> None:
    """Простой 8 с посреди записи: iSCSI обнаруживает его (NOP-Out), копит I/O, перелогинивается, без повреждений."""
    vol = volume_factory(size_mb=256, fs="none")
    assert vol.iqn
    with storage.attach(vol, via="iscsi", mount=False) as av:
        bg = storage.client_ops.start_fio_background(
            FioJob(name=f"recover-{fault}", rw="randwrite", bs="16k", size="64M", iodepth=4,
                   runtime_s=30, filename=av.device, verify="sha256"))
        time.sleep(3)
        if fault == "partition":
            with fault_injector.partitioned(framework_config.target_data_ip, seconds=8, ports=(ISCSI_PORT,)):
                pass
        else:
            pid = fault_injector.link_flap(data_iface, down_s=8)
            storage.initiator.wait_pid(pid, timeout=30)

        detail = storage.iscsi.wait_logged_in(vol.iqn, timeout=90)
        result = storage.client_ops.wait_fio(bg, timeout=240)

    assert result.ok, "I/O errors or corruption after recovery"
    assert detail.get("disk_state") in (None, "running"), detail
    # Доказательство для отчёта: инициатор заметил простой и восстановился.
    kernel = storage.initiator.run("dmesg | tail -n 300", timeout=20).stdout
    record_property("iscsi_conn_errors_logged", kernel.count("detected conn error"))


# --------------------------------------------------------------------------- #
# L4: сбои на TCP-портах
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.parametrize(
    ("mode", "max_s", "min_s"),
    [("reset", 1.5, 0.0), ("drop", 30.0, 4.5)],
    ids=["rst-fails-fast", "blackhole-times-out"],
)
def test_tcp_connect_semantics_reset_vs_blackhole(
    storage: StorageManager, fault_injector: NetworkFaultInjector, framework_config: FrameworkConfig,
    mode: str, max_s: float, min_s: float,
) -> None:
    """RST должен давать быстрый отказ (без зависания); DROP должен проявляться как таймаут (повторы SYN)."""
    ip = framework_config.target_data_ip
    probe = f"nc -z -w 5 {ip} {ISCSI_PORT}"
    assert storage.initiator.run(probe, timeout=15).ok, "portal unreachable before fault"

    fault = (fault_injector.reset_tcp_port if mode == "reset" else fault_injector.drop_tcp_port)(ISCSI_PORT, ip)
    try:
        t0 = time.monotonic()
        res = storage.initiator.run(probe, timeout=40)
        elapsed = time.monotonic() - t0
    finally:
        fault_injector.remove(fault)

    assert not res.ok, f"connection succeeded despite {mode} fault"
    assert min_s <= elapsed <= max_s, f"{mode}: failure took {elapsed:.1f}s, expected [{min_s}, {max_s}]s"
    wait_until(lambda: storage.initiator.run(probe, timeout=15).ok, timeout=20,
               description="portal reachable after fault removal")


@pytest.mark.regression
@pytest.mark.requires("nfs")
def test_nfs_hard_mount_resumes_after_port_blackhole(
    storage: StorageManager, fault_injector: NetworkFaultInjector, framework_config: FrameworkConfig,
) -> None:
    """При «чёрной дыре» на порту 2049 запись *зависает* (а не падает) и после восстановления завершается целой."""
    ex = storage.initiator
    with storage.nfs_mounted() as mnt:
        src_sha = storage.client_ops.write_test_file("/tmp/nfs-src.bin", 16)
        fault = fault_injector.drop_tcp_port(NFS_PORT, framework_config.target_data_ip)
        fault_injector.schedule_heal([fault], after_s=30)  # страховочный таймер
        try:
            pid = ex.run_background(f"cp /tmp/nfs-src.bin {mnt}/stalled.bin && sync",
                                    log_file="/tmp/nfs-stall.log")
            time.sleep(6)
            assert ex.is_running(pid), "write finished during blackhole - fault not effective"
        finally:
            fault_injector.remove(fault)
        assert ex.wait_pid(pid, timeout=180), "NFS write did not resume after the network healed"
        storage.client_ops.verify_checksum(f"{mnt}/stalled.bin", src_sha)
        storage.target_ops.verify_checksum("/exports/share/stalled.bin", src_sha)
        ex.run(f"rm -f {mnt}/stalled.bin /tmp/nfs-src.bin")


# --------------------------------------------------------------------------- #
# Плоскость управления: таймаут API не должен оставлять недоделанное состояние
# --------------------------------------------------------------------------- #


@pytest.mark.regression
def test_agent_create_survives_client_side_tcp_timeout(
    storage: StorageManager, agent: AgentClient, fault_injector: NetworkFaultInjector,
    framework_config: FrameworkConfig,
) -> None:
    """Клиент сдаётся (таймаут), пока запрос ещё выполняется. После
    восстановления сети том должен быть либо полностью создан, либо
    отсутствовать - но не создан наполовину, - и блокировки не должны остаться.
    """
    name = unique_name()
    selector = TrafficSelector(dst_ip=framework_config.target_mgmt_ip, dst_port=AGENT_PORT)
    with fault_injector.netem(NetemSpec(delay_ms=2500), selector):
        with pytest.raises(requests.exceptions.Timeout):
            agent.create_volume(name, 32, timeout=1.0)
        time.sleep(4)  # даём задержанному запросу дойти до агента и завершиться

    try:
        wait_until(lambda: name not in agent.locks(), timeout=60, description="create lock released")
        exists_api = agent.get_volume(name).status == 200
        exists_lv = storage.lv_exists(name)
        assert exists_api == exists_lv, f"half-created volume: api={exists_api} lvm={exists_lv}"
        if exists_api:
            vol = storage.refresh(name)
            assert vol.iqn and storage.tgt_has_target(vol.iqn)
    finally:
        storage.delete_volume_best_effort(name)
