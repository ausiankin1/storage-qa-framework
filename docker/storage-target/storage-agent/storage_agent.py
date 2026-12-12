#!/usr/bin/env python3
"""storage-agent: лёгкий демон управления хранилищем (плоскость управления).

Имитирует пользовательскую плоскость управления корпоративного массива хранения:

* создаёт LUN/тома как логические тома LVM внутри ``$VG_NAME``
* форматирует их (ext4 / xfs / raw) и расширяет онлайн/офлайн
* публикует их как iSCSI-таргеты через ``tgtd`` (``tgtadm``)
* держит блокировки операций по каждому тому (на файлах, переживают падение процесса)
* сохраняет состояние в JSON, чтобы тома переживали перезапуск сервиса
* предоставляет REST API, метрики Prometheus и CLI ``storagectl``

Используется только стандартная библиотека Python, поэтому демон работает
на минимальном образе узла хранения.

Режимы запуска::

    storage_agent.py serve                 # запуск демона
    storage_agent.py ctl <command> [...]   # CLI-клиент (алиас: storagectl)

ИЗВЕСТНЫЙ ДЕФЕКТ (намеренный, см. README, «Намеренный дефект BUG-1427»):
    ``VolumeService.resize_volume`` освобождает блокировку тома только на
    успешном пути. Если шаг quiesce для iSCSI упирается в таймаут, потому что
    LUN под активным вводом-выводом, ``QuiesceTimeout`` вылетает наружу и файл
    блокировки утекает. Все последующие resize/delete этого тома отклоняются с
    ``423 Locked``, пока кто-нибудь вручную не удалит зависшую блокировку, а
    записанный агентом размер расходится с реальным размером LV (lvextend уже
    выполнен). ``STORAGE_AGENT_PATCH_BUG_1427=1`` включает исправленный путь
    (quiesce до lvextend + release в ``finally``).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar
from urllib.parse import urlparse

# --------------------------------------------------------------------------- #
# Конфигурация
# --------------------------------------------------------------------------- #


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(int(default))).strip().lower() in {"1", "true", "yes", "on"}


@dataclasses.dataclass(frozen=True)
class AgentConfig:
    port: int = int(os.environ.get("AGENT_PORT", "8080"))
    bind: str = os.environ.get("AGENT_BIND", "0.0.0.0")
    vg_name: str = os.environ.get("VG_NAME", "vg_storage")
    state_file: str = os.environ.get("AGENT_STATE_FILE", "/var/lib/storage-agent/state.json")
    lock_dir: str = os.environ.get("AGENT_LOCK_DIR", "/run/storage-agent/locks")
    log_file: str = os.environ.get("AGENT_LOG_FILE", "/var/log/storage-agent/agent.log")
    iqn_prefix: str = os.environ.get("IQN_PREFIX", "iqn.2026-12.lab.storageqa")
    iscsi_enabled: bool = _env_bool("ISCSI_ENABLED", True)
    quiesce_timeout_s: float = float(os.environ.get("QUIESCE_TIMEOUT_S", "5"))
    quiesce_idle_window_s: float = float(os.environ.get("QUIESCE_IDLE_WINDOW_S", "1.0"))
    min_volume_mb: int = int(os.environ.get("MIN_VOLUME_MB", "8"))
    max_volume_mb: int = int(os.environ.get("MAX_VOLUME_MB", "4096"))
    command_timeout_s: float = float(os.environ.get("AGENT_CMD_TIMEOUT_S", "60"))
    kmsg_logging: bool = _env_bool("AGENT_KMSG_LOGGING", True)
    patch_bug_1427: bool = _env_bool("STORAGE_AGENT_PATCH_BUG_1427", False)


# Внутри контейнеров у LVM нет udev: пусть LVM сам управляет узлами /dev.
LVM_CONFIG = (
    "activation{udev_sync=0 udev_rules=0 verify_udev_operations=1} "
    "devices{obtain_device_list_from_udev=0}"
)

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
SUPPORTED_FS = ("ext4", "xfs", "none")
XFS_MIN_MB = 300  # xfsprogs >= 5.19 отказывается создавать файловые системы меньшего размера

LOG = logging.getLogger("storage-agent")


# --------------------------------------------------------------------------- #
# Ошибки (слой API отображает их на HTTP-статусы)
# --------------------------------------------------------------------------- #


class AgentError(Exception):
    status: HTTPStatus = HTTPStatus.INTERNAL_SERVER_ERROR
    code = "internal_error"

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


class ValidationError(AgentError):
    status = HTTPStatus.BAD_REQUEST
    code = "validation_error"


class NotFoundError(AgentError):
    status = HTTPStatus.NOT_FOUND
    code = "not_found"


class ConflictError(AgentError):
    status = HTTPStatus.CONFLICT
    code = "conflict"


class LockedError(AgentError):
    status = HTTPStatus.LOCKED
    code = "volume_locked"


class InsufficientStorageError(AgentError):
    status = HTTPStatus.INSUFFICIENT_STORAGE
    code = "insufficient_storage"


class QuiesceTimeout(AgentError):
    status = HTTPStatus.SERVICE_UNAVAILABLE
    code = "quiesce_timeout"


class CommandFailed(AgentError):
    status = HTTPStatus.INTERNAL_SERVER_ERROR
    code = "command_failed"


# --------------------------------------------------------------------------- #
# Логирование (файл + stderr + кольцевой буфер ядра для WARN/ERROR)
# --------------------------------------------------------------------------- #


class KmsgHandler(logging.Handler):
    """Дублирует записи WARNING и выше в /dev/kmsg, чтобы ``dmesg`` показывал ошибки демона.

    Многие демоны программно-аппаратных комплексов так делают, когда нет syslog;
    это позволяет фреймворку сопоставлять ошибки демона с событиями ядра на одной
    временной шкале.
    """

    PRIORITY: ClassVar[dict[int, int]] = {logging.WARNING: 4, logging.ERROR: 3, logging.CRITICAL: 2}

    def emit(self, record: logging.LogRecord) -> None:
        try:
            prio = self.PRIORITY.get(record.levelno, 4)
            line = f"<{prio}>storage-agent[{os.getpid()}]: {record.levelname} {record.getMessage()}\n"
            with open("/dev/kmsg", "w", encoding="utf-8") as kmsg:
                kmsg.write(line[:900])
        except OSError:
            pass  # kmsg недоступен для записи (непривилегированный контейнер) - игнорируем


def setup_logging(cfg: AgentConfig) -> None:
    os.makedirs(os.path.dirname(cfg.log_file), exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s [%(threadName)s] %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in (logging.FileHandler(cfg.log_file), logging.StreamHandler(sys.stderr)):
        handler.setFormatter(fmt)
        root.addHandler(handler)
    if cfg.kmsg_logging:
        kmsg = KmsgHandler(level=logging.WARNING)
        root.addHandler(kmsg)


# --------------------------------------------------------------------------- #
# Помощник для shell
# --------------------------------------------------------------------------- #


def run(cmd: list[str], *, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
    LOG.info("exec: %s", shlex.join(cmd))
    env = dict(os.environ, DM_DISABLE_UDEV="1", LVM_SUPPRESS_FD_WARNINGS="1")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CommandFailed(f"timeout after {timeout}s: {shlex.join(cmd)}") from exc
    if check and proc.returncode != 0:
        raise CommandFailed(
            f"command failed rc={proc.returncode}: {shlex.join(cmd)}",
            stderr=proc.stderr.strip()[-2000:],
            rc=proc.returncode,
        )
    return proc


def lvm(*args: str, timeout: float = 60.0, check: bool = True) -> subprocess.CompletedProcess[str]:
    return run([args[0], "--config", LVM_CONFIG, *args[1:]], timeout=timeout, check=check)


# --------------------------------------------------------------------------- #
# Модель + персистентность
# --------------------------------------------------------------------------- #


@dataclasses.dataclass
class Volume:
    name: str
    size_mb: int
    fs: str
    export: str  # "iscsi" | "none"
    lv_path: str
    iqn: str | None = None
    tid: int | None = None
    created_at: float = dataclasses.field(default_factory=time.time)
    resized_at: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class StateStore:
    """Атомарное сохранение JSON (запись во временный файл + fsync + rename)."""

    def __init__(self, path: str) -> None:
        self.path = path
        os.makedirs(os.path.dirname(path), exist_ok=True)

    def load(self) -> dict[str, Volume]:
        if not os.path.exists(self.path):
            return {}
        with open(self.path, encoding="utf-8") as fh:
            raw = json.load(fh)
        return {name: Volume(**data) for name, data in raw.get("volumes", {}).items()}

    def save(self, volumes: dict[str, Volume]) -> None:
        tmp = f"{self.path}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "volumes": {n: v.to_dict() for n, v in volumes.items()}}, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)


# --------------------------------------------------------------------------- #
# Блокировки
# --------------------------------------------------------------------------- #


class VolumeLockManager:
    """Эксклюзивные блокировки операций по каждому тому.

    Блокировки - это *файлы* (``O_CREAT|O_EXCL``), поэтому они видны
    операторам и тестам и переживают падение демона - точно как блокировки
    метаданных в реальных массивах. Обратная сторона: тот, кто взял блокировку,
    ОБЯЗАН освободить её на любом пути выполнения.
    """

    def __init__(self, lock_dir: str) -> None:
        self.lock_dir = lock_dir
        os.makedirs(lock_dir, exist_ok=True)
        self._mutex = threading.Lock()

    def _path(self, name: str) -> str:
        return os.path.join(self.lock_dir, f"{name}.lock")

    def acquire(self, name: str, op: str) -> None:
        with self._mutex:
            try:
                fd = os.open(self._path(name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                holder = self.holder(name)
                raise LockedError(f"volume '{name}' is locked by another operation", holder=holder) from None
            with os.fdopen(fd, "w") as fh:
                json.dump({"op": op, "pid": os.getpid(), "thread": threading.current_thread().name,
                           "acquired_at": time.time()}, fh)
            LOG.info("lock acquired volume=%s op=%s", name, op)

    def release(self, name: str) -> None:
        with self._mutex:
            try:
                os.unlink(self._path(name))
                LOG.info("lock released volume=%s", name)
            except FileNotFoundError:
                LOG.warning("release of non-held lock volume=%s", name)

    def holder(self, name: str) -> dict[str, Any] | None:
        try:
            with open(self._path(name), encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def list(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for entry in sorted(os.listdir(self.lock_dir)):
            if entry.endswith(".lock"):
                name = entry[: -len(".lock")]
                out[name] = self.holder(name)
        return out


# --------------------------------------------------------------------------- #
# Проба активности ввода-вывода блочного устройства (для quiesce)
# --------------------------------------------------------------------------- #


def dm_stat(lv_path: str) -> tuple[int, int, int]:
    """Возвращает (reads_completed, writes_completed, in_flight) для dm-узла LV."""
    # Без udev /dev/<vg>/<lv> -> /dev/mapper/<vg>-<lv> - обычный узел (без симлинка
    # на dm-N), поэтому устройство ядра определяем по номерам major:minor.
    rdev = os.stat(lv_path).st_rdev
    with open(f"/sys/dev/block/{os.major(rdev)}:{os.minor(rdev)}/stat", encoding="ascii") as fh:
        fields = [int(x) for x in fh.read().split()]
    return fields[0], fields[4], fields[8]


def io_is_active(lv_path: str, window_s: float) -> bool:
    try:
        before = dm_stat(lv_path)
        time.sleep(window_s)
        after = dm_stat(lv_path)
    except (OSError, ValueError, IndexError):
        return False  # наблюдать не можем - считаем, что простаивает
    return after[2] > 0 or after[:2] != before[:2]


# --------------------------------------------------------------------------- #
# Управление iSCSI-таргетами (tgt)
# --------------------------------------------------------------------------- #


class TgtAdmin:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def _adm(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return run(["tgtadm", "--lld", "iscsi", *args], timeout=30, check=check)

    def used_tids(self) -> set[int]:
        if not self.enabled:
            return set()
        out = self._adm("--op", "show", "--mode", "target", check=False).stdout
        return {int(m) for m in re.findall(r"^Target (\d+):", out, flags=re.M)}

    def create(self, tid: int, iqn: str, lv_path: str) -> None:
        if not self.enabled:
            return
        self._adm("--op", "new", "--mode", "target", "--tid", str(tid), "-T", iqn)
        self._adm("--op", "new", "--mode", "logicalunit", "--tid", str(tid), "--lun", "1", "-b", lv_path)
        self._adm("--op", "bind", "--mode", "target", "--tid", str(tid), "-I", "ALL")

    def delete(self, tid: int) -> None:
        if not self.enabled:
            return
        self._adm("--op", "delete", "--force", "--mode", "target", "--tid", str(tid), check=False)

    def republish_lun(self, tid: int, lv_path: str) -> None:
        """tgt читает ёмкость хранилища только при добавлении LUN."""
        if not self.enabled:
            return
        self._adm("--op", "delete", "--mode", "logicalunit", "--tid", str(tid), "--lun", "1")
        self._adm("--op", "new", "--mode", "logicalunit", "--tid", str(tid), "--lun", "1", "-b", lv_path)

    def session_count(self, tid: int) -> int:
        if not self.enabled:
            return 0
        out = self._adm("--op", "show", "--mode", "conn", "--tid", str(tid), check=False).stdout
        return len(re.findall(r"^Session:", out, flags=re.M))


# --------------------------------------------------------------------------- #
# Сервис томов (бизнес-логика)
# --------------------------------------------------------------------------- #


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.op_total: dict[tuple[str, str], int] = {}
        self.op_seconds: dict[str, float] = {}

    def observe(self, op: str, outcome: str, seconds: float) -> None:
        with self._lock:
            self.op_total[(op, outcome)] = self.op_total.get((op, outcome), 0) + 1
            self.op_seconds[op] = self.op_seconds.get(op, 0.0) + seconds


class VolumeService:
    def __init__(self, cfg: AgentConfig) -> None:
        self.cfg = cfg
        self.store = StateStore(cfg.state_file)
        self.locks = VolumeLockManager(cfg.lock_dir)
        self.tgt = TgtAdmin(cfg.iscsi_enabled)
        self.metrics = Metrics()
        self._state_lock = threading.RLock()
        self.volumes: dict[str, Volume] = self.store.load()
        self.started_at = time.time()

    # -- помощники -----------------------------------------------------------
    def _lv_path(self, name: str) -> str:
        return f"/dev/{self.cfg.vg_name}/{name}"

    def _get(self, name: str) -> Volume:
        with self._state_lock:
            vol = self.volumes.get(name)
        if vol is None:
            raise NotFoundError(f"volume '{name}' not found")
        return vol

    def _save(self) -> None:
        with self._state_lock:
            self.store.save(self.volumes)

    def vg_info(self) -> dict[str, int]:
        out = lvm("vgs", "--noheadings", "--units", "b", "--nosuffix", "-o", "vg_size,vg_free",
                  self.cfg.vg_name).stdout.split()
        return {"vg_size_bytes": int(out[0]), "vg_free_bytes": int(out[1])}

    def _lv_size_mb(self, name: str) -> int:
        out = lvm("lvs", "--noheadings", "--units", "m", "--nosuffix", "-o", "lv_size",
                  f"{self.cfg.vg_name}/{name}").stdout.strip()
        return int(float(out))

    def _prepare_new_lv(self, lv_path: str) -> None:
        lvm("vgmknodes", self.cfg.vg_name, check=False)
        deadline = time.monotonic() + 5
        while not os.path.exists(lv_path):
            if time.monotonic() > deadline:
                raise CommandFailed(f"device node {lv_path} did not appear")
            time.sleep(0.1)
        run(["wipefs", "-aq", lv_path])
        run(["dd", "if=/dev/zero", f"of={lv_path}", "bs=1M", "count=1", "oflag=direct", "conv=fsync",
             "status=none"])

    def _next_tid(self) -> int:
        used = self.tgt.used_tids() | {v.tid for v in self.volumes.values() if v.tid}
        tid = 1
        while tid in used:
            tid += 1
        return tid

    def timed(self, op: str, fn: Callable[[], Any]) -> Any:
        start = time.monotonic()
        outcome = "error"
        try:
            result = fn()
            outcome = "ok"
            return result
        finally:
            self.metrics.observe(op, outcome, time.monotonic() - start)

    # -- сверка при старте ---------------------------------------------------
    def reconcile(self) -> None:
        """Заново активирует LV и публикует iSCSI-таргеты после перезапуска."""
        lvm("vgchange", "-ay", self.cfg.vg_name, check=False)
        lvm("vgmknodes", self.cfg.vg_name, check=False)
        published = self.tgt.used_tids()
        for vol in list(self.volumes.values()):
            if not os.path.exists(vol.lv_path):
                LOG.error("reconcile: LV for volume=%s missing (%s)", vol.name, vol.lv_path)
                continue
            if vol.export == "iscsi" and vol.tid and vol.iqn and vol.tid not in published:
                try:
                    self.tgt.create(vol.tid, vol.iqn, vol.lv_path)
                    LOG.info("reconcile: re-published volume=%s tid=%s", vol.name, vol.tid)
                except AgentError as exc:
                    LOG.error("reconcile: cannot publish volume=%s: %s", vol.name, exc)
        stale = self.locks.list()
        if stale:
            LOG.warning("reconcile: found %d lock file(s) at startup: %s", len(stale), sorted(stale))

    # -- операции API --------------------------------------------------------
    def list_volumes(self) -> list[dict[str, Any]]:
        with self._state_lock:
            return [self._describe(v) for v in self.volumes.values()]

    def _describe(self, vol: Volume) -> dict[str, Any]:
        data = vol.to_dict()
        data["locked"] = self.locks.holder(vol.name) is not None
        data["sessions"] = self.tgt.session_count(vol.tid) if vol.tid else 0
        return data

    def get_volume(self, name: str) -> dict[str, Any]:
        return self._describe(self._get(name))

    def create_volume(self, payload: dict[str, Any]) -> dict[str, Any]:
        name = payload.get("name")
        size_mb = payload.get("size_mb")
        fs = payload.get("fs", "ext4")
        export = payload.get("export", "iscsi")

        if not isinstance(name, str) or not NAME_RE.match(name):
            raise ValidationError("name must match " + NAME_RE.pattern, field="name")
        if not isinstance(size_mb, int) or isinstance(size_mb, bool):
            raise ValidationError("size_mb must be an integer", field="size_mb")
        if not self.cfg.min_volume_mb <= size_mb <= self.cfg.max_volume_mb:
            raise ValidationError(
                f"size_mb must be within [{self.cfg.min_volume_mb}, {self.cfg.max_volume_mb}]", field="size_mb")
        if fs not in SUPPORTED_FS:
            raise ValidationError(f"fs must be one of {SUPPORTED_FS}", field="fs")
        if fs == "xfs" and size_mb < XFS_MIN_MB:
            raise ValidationError(f"xfs requires size_mb >= {XFS_MIN_MB}", field="size_mb")
        if export not in ("iscsi", "none"):
            raise ValidationError("export must be 'iscsi' or 'none'", field="export")

        with self._state_lock:
            if name in self.volumes:
                raise ConflictError(f"volume '{name}' already exists")
            free_mb = self.vg_info()["vg_free_bytes"] // (1024 * 1024)
            if size_mb > free_mb:
                raise InsufficientStorageError(f"requested {size_mb} MiB, VG has {free_mb} MiB free",
                                               free_mb=free_mb)
            self.locks.acquire(name, "create")
            try:
                lv_path = self._lv_path(name)
                # -Wn -Zn + собственное затирание заголовка: встроенное затирание LVM гонится
                # с созданием dm-узла без udev ("Device open 252:N has no path names").
                lvm("lvcreate", "-y", "-W", "n", "-Z", "n", "-n", name, "-L", f"{size_mb}M", self.cfg.vg_name)
                try:
                    self._prepare_new_lv(lv_path)
                    if fs == "ext4":
                        # немедленная инициализация: никакого фонового ввода-вывода ext4lazyinit на новых LUN
                        run(["mkfs.ext4", "-q", "-F", "-E", "lazy_itable_init=0,lazy_journal_init=0",
                             "-L", name[:16], lv_path], timeout=self.cfg.command_timeout_s)
                    elif fs == "xfs":
                        run(["mkfs.xfs", "-q", "-f", "-L", name[:12], lv_path], timeout=self.cfg.command_timeout_s)
                    vol = Volume(name=name, size_mb=self._lv_size_mb(name), fs=fs, export=export, lv_path=lv_path)
                    if export == "iscsi" and self.cfg.iscsi_enabled:
                        vol.tid = self._next_tid()
                        vol.iqn = f"{self.cfg.iqn_prefix}:{name}"
                        self.tgt.create(vol.tid, vol.iqn, lv_path)
                except AgentError:
                    lvm("lvremove", "-f", f"{self.cfg.vg_name}/{name}", check=False)
                    raise
                self.volumes[name] = vol
                self._save()
            finally:
                self.locks.release(name)
        LOG.info("volume created name=%s size_mb=%s fs=%s export=%s", name, size_mb, fs, export)
        return self._describe(vol)

    def _quiesce(self, vol: Volume) -> None:
        """Ждёт, пока у LUN не останется незавершённого ввода-вывода, чтобы его можно было опубликовать заново."""
        deadline = time.monotonic() + self.cfg.quiesce_timeout_s
        while time.monotonic() < deadline:
            if not io_is_active(vol.lv_path, self.cfg.quiesce_idle_window_s):
                return
            LOG.info("quiesce: volume=%s still has active I/O, waiting", vol.name)
        raise QuiesceTimeout(
            f"volume '{vol.name}' did not quiesce within {self.cfg.quiesce_timeout_s}s (active I/O)",
            volume=vol.name,
        )

    def _grow_fs(self, vol: Volume) -> None:
        if vol.fs == "ext4":
            run(["e2fsck", "-f", "-y", vol.lv_path], timeout=self.cfg.command_timeout_s, check=False)
            run(["resize2fs", vol.lv_path], timeout=self.cfg.command_timeout_s)
        elif vol.fs == "xfs":
            mnt = f"/run/storage-agent/grow-{vol.name}"
            os.makedirs(mnt, exist_ok=True)
            run(["mount", vol.lv_path, mnt])
            try:
                run(["xfs_growfs", mnt], timeout=self.cfg.command_timeout_s)
            finally:
                run(["umount", mnt], check=False)

    def _resize_locked(self, vol: Volume, new_size_mb: int, grow_fs: bool) -> dict[str, Any]:
        published = vol.export == "iscsi" and bool(vol.tid)
        if published and self.cfg.patch_bug_1427:
            # ИСПРАВЛЕНО: отказываем *до* изменения метаданных LVM, и занятый LUN остаётся без изменений.
            self._quiesce(vol)
        lvm("lvextend", "-L", f"{new_size_mb}M", f"{self.cfg.vg_name}/{vol.name}")
        if published and vol.tid:
            if not self.cfg.patch_bug_1427:
                # BUG-1427 (часть 2): к моменту этого таймаута LV уже расширен,
                # поэтому записанный size_mb расходится с реальным размером LV.
                self._quiesce(vol)
            self.tgt.republish_lun(vol.tid, vol.lv_path)
        if grow_fs and vol.fs != "none":
            if vol.tid and self.tgt.session_count(vol.tid):
                raise ConflictError("offline filesystem grow refused: initiator sessions active; "
                                    "grow the filesystem on the initiator instead")
            self._grow_fs(vol)
        with self._state_lock:
            vol.size_mb = self._lv_size_mb(vol.name)
            vol.resized_at = time.time()
            self._save()
        LOG.info("volume resized name=%s size_mb=%s", vol.name, vol.size_mb)
        return self._describe(vol)

    def resize_volume(self, name: str, payload: dict[str, Any]) -> dict[str, Any]:
        vol = self._get(name)
        new_size_mb = payload.get("size_mb")
        grow_fs = bool(payload.get("grow_fs", False))
        if not isinstance(new_size_mb, int) or isinstance(new_size_mb, bool):
            raise ValidationError("size_mb must be an integer", field="size_mb")
        if new_size_mb <= vol.size_mb:
            raise ValidationError("shrinking volumes is not supported", current_mb=vol.size_mb)
        if new_size_mb > self.cfg.max_volume_mb:
            raise ValidationError(f"size_mb exceeds max {self.cfg.max_volume_mb}", field="size_mb")
        free_mb = self.vg_info()["vg_free_bytes"] // (1024 * 1024)
        if new_size_mb - vol.size_mb > free_mb:
            raise InsufficientStorageError("not enough free extents in VG", free_mb=free_mb)

        self.locks.acquire(name, "resize")
        if self.cfg.patch_bug_1427:
            # ИСПРАВЛЕНО: блокировка освобождается на любом пути выхода.
            try:
                return self._resize_locked(vol, new_size_mb, grow_fs)
            finally:
                self.locks.release(name)

        # BUG-1427: release выполняется, только если _resize_locked() вернулся нормально.
        # QuiesceTimeout / CommandFailed пробрасываются дальше, и файл блокировки утекает.
        result = self._resize_locked(vol, new_size_mb, grow_fs)
        self.locks.release(name)
        return result

    def delete_volume(self, name: str) -> None:
        vol = self._get(name)
        self.locks.acquire(name, "delete")
        try:
            if vol.tid:
                if self.tgt.session_count(vol.tid):
                    raise ConflictError(f"volume '{name}' has active iSCSI sessions")
                self.tgt.delete(vol.tid)
            lvm("lvremove", "-f", f"{self.cfg.vg_name}/{name}")
            with self._state_lock:
                self.volumes.pop(name, None)
                self._save()
        finally:
            self.locks.release(name)
        LOG.info("volume deleted name=%s", name)

    def health(self) -> dict[str, Any]:
        status = "ok"
        details: dict[str, Any] = {}
        try:
            details.update(self.vg_info())
        except AgentError as exc:
            status = "degraded"
            details["vg_error"] = str(exc)
        tgt_ok = not self.cfg.iscsi_enabled or run(["tgtadm", "--lld", "iscsi", "--op", "show", "--mode", "sys"],
                                                   check=False, timeout=10).returncode == 0
        if not tgt_ok:
            status = "degraded"
        return {
            "status": status,
            "uptime_s": round(time.time() - self.started_at, 1),
            "volumes": len(self.volumes),
            "locks_held": len(self.locks.list()),
            "iscsi_target": "up" if tgt_ok else "down",
            "vg_name": self.cfg.vg_name,
            "patch_bug_1427": self.cfg.patch_bug_1427,
            **details,
        }

    def prometheus(self) -> str:
        lines = [
            "# HELP storage_agent_up Agent process is up.",
            "# TYPE storage_agent_up gauge",
            "storage_agent_up 1",
            "# TYPE storage_agent_volumes gauge",
            f"storage_agent_volumes {len(self.volumes)}",
            "# TYPE storage_agent_locks_held gauge",
            f"storage_agent_locks_held {len(self.locks.list())}",
        ]
        try:
            vg = self.vg_info()
            lines += ["# TYPE storage_agent_vg_free_bytes gauge",
                      f"storage_agent_vg_free_bytes {vg['vg_free_bytes']}",
                      "# TYPE storage_agent_vg_size_bytes gauge",
                      f"storage_agent_vg_size_bytes {vg['vg_size_bytes']}"]
        except AgentError:
            pass
        lines.append("# TYPE storage_agent_operations_total counter")
        for (op, outcome), count in sorted(self.metrics.op_total.items()):
            lines.append(f'storage_agent_operations_total{{op="{op}",outcome="{outcome}"}} {count}')
        lines.append("# TYPE storage_agent_operation_seconds_sum counter")
        for op, secs in sorted(self.metrics.op_seconds.items()):
            lines.append(f'storage_agent_operation_seconds_sum{{op="{op}"}} {secs:.3f}')
        return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- #
# HTTP API
# --------------------------------------------------------------------------- #


def make_handler(svc: VolumeService) -> type[BaseHTTPRequestHandler]:
    vol_re = re.compile(r"^/v1/volumes/(?P<name>[^/]+)$")
    resize_re = re.compile(r"^/v1/volumes/(?P<name>[^/]+)/resize$")

    class Handler(BaseHTTPRequestHandler):
        server_version = "storage-agent/1.4"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # перенаправляем в наш логгер
            LOG.info("http %s - %s", self.client_address[0], fmt % args)

        # -- обвязка ---------------------------------------------------------
        def _send(self, status: int, body: Any, content_type: str = "application/json") -> None:
            raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Request-ID", self.request_id)
            self.end_headers()
            self.wfile.write(raw)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            try:
                data = json.loads(self.rfile.read(length))
            except ValueError as exc:
                raise ValidationError(f"invalid JSON body: {exc}") from exc
            if not isinstance(data, dict):
                raise ValidationError("JSON body must be an object")
            return data

        def _dispatch(self, method: str) -> None:
            self.request_id = self.headers.get("X-Request-ID") or uuid.uuid4().hex[:12]
            path = urlparse(self.path).path.rstrip("/") or "/"
            try:
                status, body, ctype = self._route(method, path)
                self._send(status, body, ctype)
            except AgentError as exc:
                # 503 (занят/quiesce) - временное ожидаемое состояние -> WARNING
                level = logging.ERROR if exc.status >= 500 and exc.status != 503 else logging.WARNING
                LOG.log(level, "request_id=%s %s %s -> %d %s: %s %s", self.request_id, method, path,
                        exc.status, exc.code, exc, exc.details or "")
                self._send(exc.status, {"error": exc.code, "message": str(exc), "details": exc.details,
                                        "request_id": self.request_id})
            except Exception as exc:
                LOG.exception("request_id=%s unhandled error", self.request_id)
                self._send(500, {"error": "internal_error", "message": str(exc), "request_id": self.request_id})

        def _route(self, method: str, path: str) -> tuple[int, Any, str]:
            if method == "GET" and path == "/health":
                health = svc.health()
                return (200 if health["status"] == "ok" else 503), health, "application/json"
            if method == "GET" and path == "/metrics":
                return 200, svc.prometheus(), "text/plain; version=0.0.4"
            if method == "GET" and path == "/v1/locks":
                return 200, svc.locks.list(), "application/json"
            if path == "/v1/volumes":
                if method == "GET":
                    return 200, svc.list_volumes(), "application/json"
                if method == "POST":
                    body = self._body()
                    return 201, svc.timed("create", lambda: svc.create_volume(body)), "application/json"
            if (m := resize_re.match(path)) and method == "POST":
                body = self._body()
                return 200, svc.timed("resize", lambda: svc.resize_volume(m["name"], body)), "application/json"
            if m := vol_re.match(path):
                if method == "GET":
                    return 200, svc.get_volume(m["name"]), "application/json"
                if method == "DELETE":
                    svc.timed("delete", lambda: svc.delete_volume(m["name"]))
                    return 200, {"deleted": m["name"]}, "application/json"
            raise NotFoundError(f"no route for {method} {path}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_DELETE(self) -> None:
            self._dispatch("DELETE")

    return Handler


def serve(cfg: AgentConfig) -> None:
    setup_logging(cfg)
    svc = VolumeService(cfg)
    svc.reconcile()
    httpd = ThreadingHTTPServer((cfg.bind, cfg.port), make_handler(svc))
    httpd.daemon_threads = True
    LOG.info("storage-agent listening on %s:%d vg=%s iscsi=%s patch_bug_1427=%s",
             cfg.bind, cfg.port, cfg.vg_name, cfg.iscsi_enabled, cfg.patch_bug_1427)
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        LOG.info("storage-agent stopped")


# --------------------------------------------------------------------------- #
# CLI (storagectl)
# --------------------------------------------------------------------------- #


def ctl(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="storagectl", description="storage-agent CLI")
    parser.add_argument("--url", default=os.environ.get("STORAGE_AGENT_URL", "http://127.0.0.1:8080"))
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("health")
    sub.add_parser("metrics")
    sub.add_parser("locks")
    sub.add_parser("list")
    p = sub.add_parser("show"); p.add_argument("name")
    p = sub.add_parser("create")
    p.add_argument("name"); p.add_argument("size_mb", type=int)
    p.add_argument("--fs", default="ext4"); p.add_argument("--export", default="iscsi")
    p = sub.add_parser("resize")
    p.add_argument("name"); p.add_argument("size_mb", type=int); p.add_argument("--grow-fs", action="store_true")
    p = sub.add_parser("delete"); p.add_argument("name")
    args = parser.parse_args(argv)

    routes: dict[str, tuple[str, str, dict[str, Any] | None]] = {
        "health": ("GET", "/health", None),
        "metrics": ("GET", "/metrics", None),
        "locks": ("GET", "/v1/locks", None),
        "list": ("GET", "/v1/volumes", None),
    }
    if args.cmd in routes:
        method, path, body = routes[args.cmd]
    elif args.cmd == "show":
        method, path, body = "GET", f"/v1/volumes/{args.name}", None
    elif args.cmd == "create":
        method, path, body = "POST", "/v1/volumes", {"name": args.name, "size_mb": args.size_mb,
                                                    "fs": args.fs, "export": args.export}
    elif args.cmd == "resize":
        method, path, body = "POST", f"/v1/volumes/{args.name}/resize", {"size_mb": args.size_mb,
                                                                        "grow_fs": args.grow_fs}
    else:
        method, path, body = "DELETE", f"/v1/volumes/{args.name}", None

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(args.url + path, data=data, method=method,  # noqa: S310 - operator-supplied URL
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
            print(resp.read().decode())
            return 0
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(), file=sys.stderr)
        return 1
    except urllib.error.URLError as exc:
        print(f"storagectl: cannot reach agent at {args.url}: {exc.reason}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "ctl":
        return ctl(argv[1:])
    if argv and argv[0] == "serve":
        serve(AgentConfig())
        return 0
    print("usage: storage_agent.py {serve|ctl ...}", file=sys.stderr)
    return 64


if __name__ == "__main__":
    sys.exit(main())
