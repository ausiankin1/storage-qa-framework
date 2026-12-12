"""Параллельный ввод-вывод, целостность данных под нагрузкой, пороги производительности и BUG-1427."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

import pytest

from storage_qa_framework.config import PerfThresholds
from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.storage_manager import FioJob, LinuxStorageOps, StorageManager, Volume
from storage_qa_framework.utils.retry import wait_until

MiB = 1024 * 1024
VolumeFactory = Callable[..., Volume]

pytestmark = [pytest.mark.load, pytest.mark.requires("fio")]


@pytest.mark.smoke
def test_fio_sanity_write_verify(storage: StorageManager, volume_factory: VolumeFactory) -> None:
    vol = volume_factory(size_mb=128)
    with storage.attach(vol, via="local") as av:
        result = storage.target_ops.run_fio(
            FioJob(name="sanity", rw="randwrite", bs="4k", size="16M", directory=av.mountpoint, verify="crc32c"))
    assert result.ok
    assert result.write.io_bytes == 16 * MiB


@pytest.mark.regression
@pytest.mark.parametrize(("rw", "bs"), [("randwrite", "4k"), ("write", "64k"), ("randwrite", "1m")])
def test_parallel_fio_writers_zero_corruption(
    storage: StorageManager, volume_factory: VolumeFactory, access_path: str, rw: str, bs: str
) -> None:
    """4 параллельных задания, каждое проверяет SHA-256 каждого записанного блока."""
    vol = volume_factory(size_mb=256)
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        job = FioJob(name=f"integrity-{rw}-{bs}", rw=rw, bs=bs, size="32M", numjobs=4, iodepth=16,
                     directory=av.mountpoint, verify="sha256")
        result = LinuxStorageOps(av.executor).run_fio(job)

    assert result.verify_errors == 0 and result.error == 0
    assert result.write.io_bytes == 4 * 32 * MiB, "not all data was written"


@pytest.mark.regression
def test_randrw_iops_and_latency_thresholds(
    storage: StorageManager, volume_factory: VolumeFactory, thresholds: PerfThresholds,
    access_path: str, perf_recorder: Callable[[str, float], None],
) -> None:
    vol = volume_factory(size_mb=384)
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        job = FioJob(name="perf-randrw", rw="randrw", rwmixread=70, bs="4k", size="64M", numjobs=4,
                     iodepth=16, runtime_s=thresholds.fio_runtime_s, directory=av.mountpoint)
        r = LinuxStorageOps(av.executor).run_fio(job)

    p99_ms = max(r.read.clat_p99_us, r.write.clat_p99_us) / 1000
    perf_recorder("total_iops", r.total_iops)
    perf_recorder("read_p99_ms", r.read.clat_p99_us / 1000)
    perf_recorder("write_p99_ms", r.write.clat_p99_us / 1000)
    assert r.total_iops >= thresholds.min_randrw_iops, f"IOPS {r.total_iops:.0f} < {thresholds.min_randrw_iops}"
    assert p99_ms <= thresholds.max_randrw_p99_ms, f"p99 {p99_ms:.1f}ms > {thresholds.max_randrw_p99_ms}ms"


@pytest.mark.regression
def test_sequential_write_throughput(
    storage: StorageManager, volume_factory: VolumeFactory, thresholds: PerfThresholds,
    perf_recorder: Callable[[str, float], None],
) -> None:
    vol = volume_factory(size_mb=256, fs="none")
    r = storage.target_ops.run_fio(FioJob(name="perf-seq", rw="write", bs="1m", size="128M", iodepth=8,
                                          filename=vol.lv_path))
    mib_s = r.write.bw_kib_s / 1024
    perf_recorder("seq_write_mib_s", mib_s)
    perf_recorder("seq_write_p99_ms", r.write.clat_p99_us / 1000)
    assert mib_s >= thresholds.min_seq_write_mib_s
    assert r.write.clat_p99_us / 1000 <= thresholds.max_seq_p99_ms


@pytest.mark.regression
def test_concurrent_file_writers_checksum_integrity(
    storage: StorageManager, volume_factory: VolumeFactory, access_path: str
) -> None:
    """8 параллельных писателей, затем холодное перечитывание (сброс кэша + перемонтирование) каждого файла."""
    vol = volume_factory(size_mb=128)
    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        ops = LinuxStorageOps(av.executor)
        paths = [av.path(f"writer-{i}.bin") for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            checksums = dict(zip(paths, pool.map(lambda p: ops.write_test_file(p, 4), paths), strict=True))
        assert len(set(checksums.values())) == len(paths), "writers produced identical data"
        ops.sync_and_drop_caches()
        for path, sha in checksums.items():
            ops.verify_checksum(path, sha)

    with storage.attach(vol, via=access_path) as av:  # type: ignore[arg-type]
        ops = LinuxStorageOps(av.executor)
        for path, sha in checksums.items():
            ops.verify_checksum(av.path(path.rsplit("/", 1)[1]), sha)


@pytest.mark.regression
def test_iostat_observes_device_activity_under_load(storage: StorageManager, volume_factory: VolumeFactory) -> None:
    vol = volume_factory(size_mb=128, fs="none")
    ops = storage.target_ops
    bg = ops.start_fio_background(FioJob(name="iostat-load", rw="randwrite", bs="4k", size="64M",
                                         runtime_s=8, filename=vol.lv_path))
    samples = ops.iostat(vol.lv_path, interval_s=1, count=4)
    ops.wait_fio(bg, timeout=60, check_integrity=False)

    assert samples, "iostat returned no samples for the LV"
    assert max(s.writes_per_s for s in samples) > 0, f"no write activity observed: {samples}"
    assert max(s.util_pct for s in samples) > 0


# --------------------------------------------------------------------------- #
# BUG-1427 - утечка блокировки, когда resize гонится с активным вводом-выводом
# --------------------------------------------------------------------------- #


@pytest.mark.regression
@pytest.mark.bug("BUG-1427")
def test_resize_under_active_io_does_not_leak_volume_lock(
    storage: StorageManager, agent: AgentClient, volume_factory: VolumeFactory
) -> None:
    """Изменение размера опубликованного LUN во время ввода-вывода должно либо
    пройти успешно, либо корректно отказать (503 quiesce_timeout). В обоих
    случаях после остановки ввода-вывода:

    1. на томе не должно оставаться блокировки операции,
    2. размер у агента должен совпадать с реальным размером LV,
    3. томом по-прежнему можно управлять (удаление проходит).

    Тестируемая сборка storage-agent теряет блокировку при таймауте quiesce
    (см. README, «Намеренный дефект BUG-1427»); этот тест её ловит.
    """
    vol = volume_factory(size_mb=128, fs="none")
    ops = storage.target_ops
    # Запись в сырое устройство LV ведёт себя как инициатор, пишущий поток в LUN.
    bg = ops.start_fio_background(FioJob(name="bug1427-load", rw="randwrite", bs="4k", size="96M",
                                         iodepth=8, runtime_s=20, filename=vol.lv_path))
    wait_until(lambda: storage.target.run("pgrep -f bug1427-load").ok, timeout=15,
               description="fio load running")
    time.sleep(2)  # даём вводу-выводу выйти на установившийся режим, чтобы проба активности агента его увидела

    resp = agent.resize_volume(vol.name, 192, timeout=60)
    assert resp.status in (200, 503), f"unexpected resize outcome: HTTP {resp.status} {resp.body}"
    ops.wait_fio(bg, timeout=90, check_integrity=False)

    problems: list[str] = []
    locks = agent.locks()
    if vol.name in locks:
        problems.append(f"stale lock left by resize (HTTP {resp.status} {resp.body.get('error')}): "
                        f"{locks[vol.name]}")
    lv_mb = storage.lv_size_bytes(vol) // MiB
    agent_mb = storage.refresh(vol).size_mb
    if lv_mb != agent_mb:
        problems.append(f"metadata drift: agent reports {agent_mb} MiB, LV is {lv_mb} MiB")
    delete = agent.delete_volume(vol.name)
    if delete.status != 200:
        problems.append(f"volume unmanageable after resize: DELETE -> HTTP {delete.status} {delete.body}")

    assert not problems, "BUG-1427 regression:\n  - " + "\n  - ".join(problems)
