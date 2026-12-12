"""Слой абстракции хранилища: тома/LUN, подключение iSCSI и NFS, fio, целостность.

Слои::

    StorageManager (фасад, которым пользуются тесты)
      ├── AgentClient           плоскость управления (create/resize/delete LUN)
      ├── LinuxStorageOps       помощники плоскости данных на *любом* Linux-узле
      ├── IscsiInitiator        open-iscsi (iscsiadm) на клиентском узле
      └── NfsClient             монтирование NFSv4 на клиентском узле

:class:`StorageInitiator` - кроссплатформенный контракт; реализация для Linux
находится здесь, для Windows - в ``win_client_adapter.py``.
"""

from __future__ import annotations

import abc
import contextlib
import logging
import os
import shlex
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.executor import CommandExecutor, CommandResult
from storage_qa_framework.exceptions import CommandError, DataIntegrityError, WaitTimeout
from storage_qa_framework.utils.parsers import (
    BlockDevice,
    DiskUsage,
    FioResult,
    IostatSample,
    IscsiSession,
    parse_df,
    parse_fio_json,
    parse_iostat_json,
    parse_iscsi_session_detail,
    parse_iscsi_sessions,
    parse_lsblk_json,
)
from storage_qa_framework.utils.retry import wait_until

LOG = logging.getLogger(__name__)

AccessPath = Literal["local", "iscsi"]


# =============================================================================
# Модель данных
# =============================================================================


@dataclass(frozen=True)
class Volume:
    name: str
    size_mb: int
    fs: str
    export: str
    lv_path: str
    iqn: str | None
    tid: int | None
    locked: bool = False
    sessions: int = 0

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> Volume:
        return cls(
            name=data["name"], size_mb=int(data["size_mb"]), fs=data["fs"], export=data["export"],
            lv_path=data["lv_path"], iqn=data.get("iqn"), tid=data.get("tid"),
            locked=bool(data.get("locked", False)), sessions=int(data.get("sessions", 0)),
        )


@dataclass
class AttachedVolume:
    """Том, доступный как блочное устройство (и, возможно, смонтированный) на каком-либо узле."""

    volume: Volume
    executor: CommandExecutor
    device: str
    via: AccessPath
    mountpoint: str | None = None

    def path(self, *parts: str) -> str:
        if not self.mountpoint:
            raise RuntimeError(f"{self.volume.name} is not mounted")
        return os.path.join(self.mountpoint, *parts)


@dataclass(frozen=True)
class FioJob:
    """Декларативное задание fio -> командная строка."""

    name: str
    rw: str = "randrw"
    bs: str = "4k"
    size: str = "64M"
    filename: str | None = None
    directory: str | None = None
    numjobs: int = 1
    iodepth: int = 16
    runtime_s: int | None = None
    rwmixread: int | None = None
    direct: bool = True
    ioengine: str = "libaio"
    verify: str | None = None              # sha256 | crc32c | md5 | None
    extra: tuple[str, ...] = field(default_factory=tuple)

    def to_cli(self, output: str | None = None) -> str:
        args = [
            "fio", f"--name={self.name}", f"--rw={self.rw}", f"--bs={self.bs}", f"--size={self.size}",
            f"--numjobs={self.numjobs}", f"--iodepth={self.iodepth}", f"--ioengine={self.ioengine}",
            f"--direct={int(self.direct)}", "--group_reporting", "--output-format=json",
        ]
        if self.filename:
            args.append(f"--filename={self.filename}")
        if self.directory:
            args.append(f"--directory={self.directory}")
        if self.runtime_s:
            args += [f"--runtime={self.runtime_s}", "--time_based"]
        if self.rwmixread is not None:
            args.append(f"--rwmixread={self.rwmixread}")
        if self.verify:
            args += [f"--verify={self.verify}", "--do_verify=1", "--verify_fatal=1", "--verify_dump=1"]
            if self.runtime_s:  # задания по времени никогда не доходят до финальной фазы проверки
                args.append("--verify_backlog=512")
        if output:
            args.append(f"--output={output}")
        args += list(self.extra)
        return shlex.join(args)


@dataclass(frozen=True)
class BackgroundFio:
    pid: int
    output_file: str
    log_file: str
    executor: CommandExecutor


# =============================================================================
# Кроссплатформенный контракт инициатора
# =============================================================================


class StorageInitiator(abc.ABC):
    """Что тесту нужно от *любой* клиентской ОС хранения (Linux, Windows...)."""

    @abc.abstractmethod
    def iscsi_login(self, portal: str, iqn: str) -> str:
        """Логин в *iqn* через *portal*; возвращает идентификатор блочного устройства в ОС."""

    @abc.abstractmethod
    def iscsi_logout(self, portal: str, iqn: str) -> None: ...

    @abc.abstractmethod
    def write_test_file(self, path: str, size_mb: int) -> str:
        """Пишет случайные данные; возвращает их SHA-256 (hex, нижний регистр)."""

    @abc.abstractmethod
    def checksum(self, path: str) -> str: ...


# =============================================================================
# Общие помощники плоскости данных для Linux
# =============================================================================


class LinuxStorageOps:
    def __init__(self, executor: CommandExecutor) -> None:
        self.ex = executor

    # -- файловая система / монтирование ---------------------------------------
    def mkfs(self, device: str, fstype: str, block_size: int | None = None) -> CommandResult:
        opts = {"ext4": "-q -F", "xfs": "-q -f"}[fstype]
        bs = ""
        if block_size:
            bs = f"-b {block_size}" if fstype == "ext4" else f"-b size={block_size}"
        return self.ex.run(f"mkfs.{fstype} {opts} {bs} {shlex.quote(device)}", timeout=180)

    def mount(self, device: str, mountpoint: str, options: str = "") -> None:
        opt = f"-o {shlex.quote(options)}" if options else ""
        self.ex.run(f"mkdir -p {shlex.quote(mountpoint)} && mount {opt} {shlex.quote(device)} "
                    f"{shlex.quote(mountpoint)}", timeout=60, check=True)

    def umount(self, mountpoint: str, lazy: bool = False) -> None:
        flag = "-l" if lazy else ""
        self.ex.run(f"sync; mountpoint -q {shlex.quote(mountpoint)} && umount {flag} {shlex.quote(mountpoint)}; "
                    f"rmdir {shlex.quote(mountpoint)} 2>/dev/null; true", timeout=120)

    def is_mounted(self, mountpoint: str) -> bool:
        return self.ex.run(f"mountpoint -q {shlex.quote(mountpoint)}", timeout=10).ok

    def sync_and_drop_caches(self) -> None:
        """Добивается, чтобы следующее чтение шло с устройства, а не из page cache."""
        self.ex.run("sync && echo 3 > /proc/sys/vm/drop_caches", timeout=120)

    # -- состояние ---------------------------------------------------------------
    def df(self, path: str) -> DiskUsage:
        rows = parse_df(self.ex.run(f"df -P -B1 {shlex.quote(path)}", check=True).stdout)
        return rows[0]

    def lsblk(self, device: str | None = None) -> list[BlockDevice]:
        dev = shlex.quote(device) if device else ""
        out = self.ex.run(f"lsblk -J -b -o NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT {dev}", check=True).stdout
        return parse_lsblk_json(out)

    def blockdev_size(self, device: str) -> int:
        return int(self.ex.run(f"blockdev --getsize64 {shlex.quote(device)}", check=True).stdout.strip())

    def fstype(self, device: str) -> str:
        return self.ex.run(f"blkid -o value -s TYPE {shlex.quote(device)}", timeout=15).stdout.strip()

    def iostat(self, device: str, interval_s: int = 1, count: int = 3) -> list[IostatSample]:
        # имя ядра (dm-3, sdb) - его используют iostat/diskstats, в отличие от алиасов /dev/mapper
        dev = self.ex.run(f"lsblk -dno KNAME {shlex.quote(device)}", check=True).stdout.strip()
        out = self.ex.run(f"iostat -dxk -o JSON {dev} {interval_s} {count}",
                          timeout=interval_s * count + 15, check=True).stdout
        return [s for sample in parse_iostat_json(out) for s in sample if s.device == dev]

    # -- целостность данных ----------------------------------------------------
    def write_test_file(self, path: str, size_mb: int, *, direct: bool = False) -> str:
        oflag = "oflag=direct" if direct else ""
        self.ex.run(
            f"dd if=/dev/urandom of={shlex.quote(path)} bs=1M count={size_mb} {oflag} conv=fsync status=none",
            timeout=max(120, size_mb * 2), check=True,
        )
        return self.checksum(path)

    def checksum(self, path: str, algo: str = "sha256") -> str:
        out = self.ex.run(f"{algo}sum {shlex.quote(path)}", timeout=300, check=True).stdout
        return out.split()[0]

    def verify_checksum(self, path: str, expected: str, algo: str = "sha256") -> None:
        actual = self.checksum(path, algo)
        if actual != expected:
            raise DataIntegrityError(f"{self.ex.host}:{path} {algo} mismatch: expected {expected}, got {actual}")

    def fill_until_full(self, path: str, block: str = "1M") -> CommandResult:
        """Пишет нули, пока файловая система не откажет (ожидается ENOSPC)."""
        return self.ex.run(f"dd if=/dev/zero of={shlex.quote(path)} bs={block} conv=fsync status=none",
                           timeout=600)

    # -- fio -------------------------------------------------------------------------
    def run_fio_raw(self, job: FioJob, timeout: float | None = None) -> CommandResult:
        budget = timeout or (job.runtime_s or 60) * 3 + 120
        return self.ex.run(job.to_cli(), timeout=budget)

    def run_fio(self, job: FioJob, *, check_integrity: bool = True, timeout: float | None = None) -> FioResult:
        res = self.run_fio_raw(job, timeout)
        try:
            result = parse_fio_json(res.stdout)
        except ValueError as exc:
            raise CommandError(res, f"fio produced no parsable JSON: {exc}\n{res.stderr[-1500:]}") from exc
        if check_integrity and not result.ok:
            raise DataIntegrityError(
                f"fio job '{job.name}' reported error={result.error} verify_errors={result.verify_errors}\n"
                f"{res.stderr[-2000:]}"
            )
        return result

    def start_fio_background(self, job: FioJob) -> BackgroundFio:
        tag = f"{job.name}-{uuid.uuid4().hex[:6]}"
        output, log = f"/tmp/fio-{tag}.json", f"/tmp/fio-{tag}.log"
        pid = self.ex.run_background(job.to_cli(output=output), log_file=log)
        LOG.info("fio '%s' started in background on %s (pid %d)", job.name, self.ex.host, pid)
        return BackgroundFio(pid, output, log, self.ex)

    def wait_fio(self, bg: BackgroundFio, timeout: float, *, check_integrity: bool = True) -> FioResult:
        if not bg.executor.wait_pid(bg.pid, timeout):
            bg.executor.kill(bg.pid, "KILL")
            raise WaitTimeout(f"background fio pid {bg.pid} still running after {timeout}s")
        out = bg.executor.run(f"cat {bg.output_file}", check=True).stdout
        result = parse_fio_json(out)
        if check_integrity and not result.ok:
            log = bg.executor.run(f"tail -n 50 {bg.log_file}").stdout
            raise DataIntegrityError(f"background fio failed error={result.error} "
                                     f"verify_errors={result.verify_errors}\n{log}")
        return result


# =============================================================================
# iSCSI-инициатор (open-iscsi)
# =============================================================================


class IscsiInitiator:
    def __init__(self, executor: CommandExecutor, portal_port: int = 3260) -> None:
        self.ex = executor
        self.port = portal_port

    def _portal(self, ip: str) -> str:
        return f"{ip}:{self.port}"

    def discover(self, ip: str) -> list[str]:
        out = self.ex.run(f"iscsiadm -m discovery -t sendtargets -p {self._portal(ip)}", timeout=30,
                          check=True).stdout
        return [line.split()[-1] for line in out.splitlines() if line.strip()]

    def login(self, ip: str, iqn: str) -> None:
        portal = self._portal(ip)
        self.ex.run(f"iscsiadm -m discovery -t sendtargets -p {portal} >/dev/null", timeout=30, check=True)
        self.ex.run(f"iscsiadm -m node -T {shlex.quote(iqn)} -p {portal} --login", timeout=60, check=True)

    def logout(self, ip: str, iqn: str) -> None:
        portal = self._portal(ip)
        self.ex.run(f"iscsiadm -m node -T {shlex.quote(iqn)} -p {portal} --logout", timeout=60)
        self.ex.run(f"iscsiadm -m node -T {shlex.quote(iqn)} -p {portal} -o delete", timeout=30)

    def sessions(self) -> list[IscsiSession]:
        res = self.ex.run("iscsiadm -m session", timeout=15)
        return parse_iscsi_sessions(res.stdout) if res.ok else []  # rc=21: нет сессий

    def session_for(self, iqn: str) -> IscsiSession | None:
        return next((s for s in self.sessions() if s.target_iqn == iqn), None)

    def session_detail(self, iqn: str) -> dict[str, str]:
        sess = self.session_for(iqn)
        if not sess:
            return {}
        return parse_iscsi_session_detail(
            self.ex.run(f"iscsiadm -m session -r {sess.sid} -P 3", timeout=15).stdout)

    def device_for(self, iqn: str, timeout: float = 30) -> str:
        def attached() -> str | None:
            disk = self.session_detail(iqn).get("attached_disk")
            if disk and self.ex.run(f"test -b /dev/{disk}", timeout=10).ok:
                return f"/dev/{disk}"
            return None

        return wait_until(attached, timeout=timeout, interval=1, description=f"SCSI disk for {iqn}")

    def rescan(self, iqn: str) -> None:
        sess = self.session_for(iqn)
        if sess:
            self.ex.run(f"iscsiadm -m session -r {sess.sid} --rescan", timeout=30, check=True)

    def wait_logged_in(self, iqn: str, timeout: float) -> dict[str, str]:
        return wait_until(
            lambda: (d := self.session_detail(iqn)).get("session_state") == "LOGGED_IN" and d,
            timeout=timeout, interval=1, description=f"iSCSI session {iqn} LOGGED_IN",
        )


class LinuxInitiator(StorageInitiator):
    """Реализация кроссплатформенного контракта инициатора для Linux."""

    def __init__(self, executor: CommandExecutor) -> None:
        self.iscsi = IscsiInitiator(executor)
        self.ops = LinuxStorageOps(executor)

    def iscsi_login(self, portal: str, iqn: str) -> str:
        self.iscsi.login(portal, iqn)
        return self.iscsi.device_for(iqn)

    def iscsi_logout(self, portal: str, iqn: str) -> None:
        self.iscsi.logout(portal, iqn)

    def write_test_file(self, path: str, size_mb: int) -> str:
        return self.ops.write_test_file(path, size_mb)

    def checksum(self, path: str) -> str:
        return self.ops.checksum(path)


# =============================================================================
# NFS-клиент
# =============================================================================


class NfsClient:
    DEFAULT_OPTS = "vers=4.1,proto=tcp,hard,timeo=50,retrans=3"

    def __init__(self, executor: CommandExecutor) -> None:
        self.ex = executor

    def mount(self, server: str, export: str, mountpoint: str, options: str = DEFAULT_OPTS) -> None:
        self.ex.run(f"mkdir -p {shlex.quote(mountpoint)} && mount -t nfs4 -o {shlex.quote(options)} "
                    f"{server}:{shlex.quote(export)} {shlex.quote(mountpoint)}", timeout=60, check=True)

    def umount(self, mountpoint: str) -> None:
        self.ex.run(f"umount -f -l {shlex.quote(mountpoint)} 2>/dev/null; rmdir {shlex.quote(mountpoint)} "
                    f"2>/dev/null; true", timeout=60)

    def stats(self) -> str:
        return self.ex.run("cat /proc/self/mountstats | grep -A40 'fstype nfs4' | head -80", timeout=15).stdout


# =============================================================================
# Фасад
# =============================================================================


class StorageManager:
    """Высокоуровневые операции с хранилищем, которые используют наборы тестов."""

    def __init__(
        self,
        agent: AgentClient,
        target: CommandExecutor,
        initiator: CommandExecutor,
        data_ip: str,
        mount_root: str = "/mnt/qa",
    ) -> None:
        self.agent = agent
        self.target = target
        self.initiator = initiator
        self.data_ip = data_ip
        self.mount_root = mount_root
        self.target_ops = LinuxStorageOps(target)
        self.client_ops = LinuxStorageOps(initiator)
        self.iscsi = IscsiInitiator(initiator)
        self.nfs = NfsClient(initiator)

    # -- тома ------------------------------------------------------------------
    def provision_volume(self, name: str, size_mb: int, fs: str = "ext4", export: str = "iscsi") -> Volume:
        resp = self.agent.create_volume(name, size_mb, fs=fs, export=export).expect(201)
        vol = Volume.from_api(resp.json)
        LOG.info("provisioned %s (%d MiB, %s, %s)", vol.name, vol.size_mb, vol.fs, vol.export)
        return vol

    def refresh(self, volume: Volume | str) -> Volume:
        name = volume if isinstance(volume, str) else volume.name
        return Volume.from_api(self.agent.get_volume(name).expect(200).json)

    def lv_size_bytes(self, volume: Volume) -> int:
        return self.target_ops.blockdev_size(volume.lv_path)

    def lv_exists(self, name: str, vg: str = "vg_storage") -> bool:
        return self.target.run(f"lvs {vg}/{shlex.quote(name)}", timeout=15).ok

    def tgt_has_target(self, iqn: str) -> bool:
        out = self.target.run("tgtadm --lld iscsi --op show --mode target", timeout=15).stdout
        return iqn in out

    # -- подключение / монтирование ------------------------------------------------
    @contextlib.contextmanager
    def attach(self, volume: Volume, via: AccessPath = "local", mount: bool = True,
               mount_options: str = "") -> Iterator[AttachedVolume]:
        """Делает *volume* блочным устройством на целевом узле (local) или клиенте (iSCSI)."""
        if via == "iscsi":
            if not volume.iqn:
                raise ValueError(f"{volume.name} is not exported over iSCSI")
            self.iscsi.login(self.data_ip, volume.iqn)
            executor = self.initiator
            device = self.iscsi.device_for(volume.iqn)
        else:
            executor, device = self.target, volume.lv_path
        attached = AttachedVolume(volume, executor, device, via)
        ops = LinuxStorageOps(executor)
        try:
            if mount and volume.fs != "none":
                attached.mountpoint = f"{self.mount_root}/{volume.name}-{via}"
                ops.mount(device, attached.mountpoint, mount_options)
            yield attached
        finally:
            if attached.mountpoint:
                ops.umount(attached.mountpoint)
                if ops.is_mounted(attached.mountpoint):
                    ops.umount(attached.mountpoint, lazy=True)
            if via == "iscsi" and volume.iqn:
                self.iscsi.logout(self.data_ip, volume.iqn)

    @contextlib.contextmanager
    def nfs_mounted(self, export: str = "/share", options: str = NfsClient.DEFAULT_OPTS) -> Iterator[str]:
        mountpoint = f"{self.mount_root}/nfs-{uuid.uuid4().hex[:6]}"
        self.nfs.mount(self.data_ip, export, mountpoint, options)
        try:
            yield mountpoint
        finally:
            self.nfs.umount(mountpoint)

    # -- очистка ---------------------------------------------------------------------
    def force_cleanup(self, prefix: str = "qa-") -> list[str]:
        """Удаляет по возможности все ресурсы, принадлежащие тестам (очистка сессии)."""
        removed: list[str] = []
        self.initiator.run(f"for m in $(awk '$2 ~ \"^{self.mount_root}/\" {{print $2}}' /proc/mounts); "
                           f"do umount -l $m; done; true", timeout=60)
        self.target.run(f"for m in $(awk '$2 ~ \"^{self.mount_root}/\" {{print $2}}' /proc/mounts); "
                        f"do umount -l $m; done; true", timeout=60)
        for sess in self.iscsi.sessions():
            if f":{prefix}" in sess.target_iqn:
                self.iscsi.logout(sess.portal.split(":")[0], sess.target_iqn)
        for vol in self.agent.list_volumes():
            if vol["name"].startswith(prefix) and self.delete_volume_best_effort(vol["name"]):
                removed.append(vol["name"])
        return removed

    def delete_volume_best_effort(self, name: str) -> bool:
        """Помощник очистки: удаляет том, снимая зависшую блокировку. Не бросает исключений."""
        try:
            resp = self.agent.delete_volume(name)
            if resp.status == 423:  # зависшая блокировка (например, BUG-1427) - снимаем ради изоляции тестов
                LOG.warning("teardown: breaking stale lock on %s: %s", name, resp.body)
                self.target.run(f"rm -f /run/storage-agent/locks/{shlex.quote(name)}.lock")
                resp = self.agent.delete_volume(name)
            if resp.status in (200, 404):
                return resp.status == 200
            LOG.error("teardown could not delete %s: HTTP %s %s", name, resp.status, resp.body)
        except Exception as exc:  # noqa: BLE001 - teardown must not mask the test result
            LOG.error("teardown could not delete %s: %s", name, exc)
        return False


def unique_name(prefix: str = "qa") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}-{int(time.time()) % 10000}"
