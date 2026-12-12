"""Чистые парсеры вывода Linux-утилит.

Не выполняют ввод-вывод, поэтому проверяются unit-тестами на сохранённом
выводе (``tests/unit/test_parsers.py``) - ошибки разбора являются источником
ложных результатов номер один во фреймворках тестирования инфраструктуры.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- #
# dmesg
# --------------------------------------------------------------------------- #

_ISO_RE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[,.]\d+[+-]\d{2}:?\d{2})\s+(?P<msg>.*)$")
_MONO_RE = re.compile(r"^\[\s*(?P<ts>\d+\.\d+)\]\s+(?P<msg>.*)$")


@dataclass(frozen=True)
class DmesgEntry:
    timestamp: str
    message: str
    raw: str


def parse_dmesg(text: str) -> list[DmesgEntry]:
    entries: list[DmesgEntry] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        m = _ISO_RE.match(line) or _MONO_RE.match(line)
        if m:
            entries.append(DmesgEntry(m["ts"], m["msg"], line))
        else:
            entries.append(DmesgEntry("", line.strip(), line))
    return entries


# --------------------------------------------------------------------------- #
# df / lsblk
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DiskUsage:
    filesystem: str
    size_bytes: int
    used_bytes: int
    avail_bytes: int
    use_pct: int
    mountpoint: str

    @property
    def free_pct(self) -> float:
        return 100.0 * self.avail_bytes / self.size_bytes if self.size_bytes else 0.0


def parse_df(text: str) -> list[DiskUsage]:
    """Разбирает вывод ``df -P -B1``."""
    rows: list[DiskUsage] = []
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 6:
            continue
        rows.append(DiskUsage(parts[0], int(parts[1]), int(parts[2]), int(parts[3]),
                              int(parts[4].rstrip("%")), " ".join(parts[5:])))
    return rows


@dataclass(frozen=True)
class BlockDevice:
    name: str
    path: str
    size_bytes: int
    type: str
    fstype: str | None
    mountpoint: str | None
    children: tuple[BlockDevice, ...] = ()


def parse_lsblk_json(text: str) -> list[BlockDevice]:
    """Разбирает ``lsblk -J -b -o NAME,PATH,SIZE,TYPE,FSTYPE,MOUNTPOINT``."""

    def build(node: dict[str, Any]) -> BlockDevice:
        return BlockDevice(
            name=node["name"],
            path=node.get("path") or f"/dev/{node['name']}",
            size_bytes=int(node.get("size") or 0),
            type=node.get("type", ""),
            fstype=node.get("fstype"),
            mountpoint=node.get("mountpoint"),
            children=tuple(build(c) for c in node.get("children", [])),
        )

    return [build(n) for n in json.loads(text).get("blockdevices", [])]


# --------------------------------------------------------------------------- #
# fio
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class FioDirectionStats:
    io_bytes: int
    bw_kib_s: float
    iops: float
    clat_mean_us: float
    clat_p99_us: float
    clat_p999_us: float


@dataclass(frozen=True)
class FioResult:
    job_name: str
    error: int
    read: FioDirectionStats
    write: FioDirectionStats
    verify_errors: int
    raw: dict[str, Any] = field(repr=False, compare=False)

    @property
    def total_iops(self) -> float:
        return self.read.iops + self.write.iops

    @property
    def ok(self) -> bool:
        return self.error == 0 and self.verify_errors == 0


def _fio_dir(d: dict[str, Any]) -> FioDirectionStats:
    clat = d.get("clat_ns") or {}
    pct = clat.get("percentile") or {}

    def p(key: str) -> float:
        return float(pct.get(key, 0.0)) / 1000.0

    return FioDirectionStats(
        io_bytes=int(d.get("io_bytes", 0)),
        bw_kib_s=float(d.get("bw", 0.0)),
        iops=float(d.get("iops", 0.0)),
        clat_mean_us=float(clat.get("mean", 0.0)) / 1000.0,
        clat_p99_us=p("99.000000"),
        clat_p999_us=p("99.900000"),
    )


def parse_fio_json(text: str) -> FioResult:
    """Разбирает ``fio --output-format=json`` (ожидается ``--group_reporting``).

    fio может печатать предупреждения перед JSON-документом; пропускаем всё до первой '{'.
    """
    start = text.find("{")
    if start < 0:
        raise ValueError(f"no JSON object in fio output: {text[:300]!r}")
    data = json.loads(text[start:])
    jobs = data.get("jobs") or []
    if not jobs:
        raise ValueError("fio JSON contains no jobs")
    job = jobs[0]
    verify_errors = sum(int(j.get("verify_errors", 0) or 0) for j in jobs)
    error = max(int(j.get("error", 0) or 0) for j in jobs)
    return FioResult(
        job_name=job.get("jobname", ""),
        error=error,
        read=_fio_dir(job.get("read", {})),
        write=_fio_dir(job.get("write", {})),
        verify_errors=verify_errors,
        raw=data,
    )


# --------------------------------------------------------------------------- #
# iostat
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class IostatSample:
    device: str
    reads_per_s: float
    writes_per_s: float
    read_kb_s: float
    write_kb_s: float
    util_pct: float
    avg_queue: float


def parse_iostat_json(text: str) -> list[list[IostatSample]]:
    """Разбирает ``iostat -dxk -o JSON <dev> <interval> <count>`` -> выборки по интервалам."""
    data = json.loads(text)
    out: list[list[IostatSample]] = []
    for host in data["sysstat"]["hosts"]:
        for stat in host["statistics"]:
            sample = [
                IostatSample(
                    device=d["disk_device"],
                    reads_per_s=float(d.get("r/s", 0.0)),
                    writes_per_s=float(d.get("w/s", 0.0)),
                    read_kb_s=float(d.get("rkB/s", 0.0)),
                    write_kb_s=float(d.get("wkB/s", 0.0)),
                    util_pct=float(d.get("util", 0.0)),
                    avg_queue=float(d.get("aqu-sz", d.get("avgqu-sz", 0.0))),
                )
                for d in stat.get("disk", [])
            ]
            out.append(sample)
    return out


# --------------------------------------------------------------------------- #
# Счётчики TCP/IP
# --------------------------------------------------------------------------- #


def parse_proc_net_snmp(text: str, proto: str = "Tcp") -> dict[str, int]:
    """Разбирает пары строк заголовков/значений из ``/proc/net/snmp`` (или netstat)."""
    lines = [line for line in text.splitlines() if line.startswith(f"{proto}:")]
    if len(lines) < 2:
        return {}
    keys = lines[0].split()[1:]
    values = lines[1].split()[1:]
    return {k: int(v) for k, v in zip(keys, values, strict=False)}


_SS_RETRANS_RE = re.compile(r"\bretrans:(?P<cur>\d+)/(?P<total>\d+)")


def parse_ss_retrans(text: str) -> int:
    """Суммирует повторные передачи по всем сокетам в выводе ``ss -tin``."""
    return sum(int(m["total"]) for m in _SS_RETRANS_RE.finditer(text))


@dataclass(frozen=True)
class QdiscStats:
    kind: str
    handle: str
    parent: str
    params: str
    sent_bytes: int
    sent_pkts: int
    dropped: int


_QDISC_RE = re.compile(r"^qdisc (?P<kind>\S+) (?P<handle>\S+) (?P<parent>root|parent \S+)\s*(?P<params>.*)$")
_SENT_RE = re.compile(r"Sent (?P<bytes>\d+) bytes (?P<pkts>\d+) pkt \(dropped (?P<dropped>\d+)")


def parse_tc_qdisc(text: str) -> list[QdiscStats]:
    """Разбирает ``tc -s qdisc show dev <if>``."""
    out: list[QdiscStats] = []
    current: dict[str, Any] | None = None
    for line in text.splitlines():
        line = line.strip()
        if m := _QDISC_RE.match(line):
            if current:
                out.append(QdiscStats(**current))
            current = {"kind": m["kind"], "handle": m["handle"], "parent": m["parent"].replace("parent ", ""),
                       "params": m["params"].strip(), "sent_bytes": 0, "sent_pkts": 0, "dropped": 0}
        elif current and (s := _SENT_RE.search(line)):
            current.update(sent_bytes=int(s["bytes"]), sent_pkts=int(s["pkts"]), dropped=int(s["dropped"]))
    if current:
        out.append(QdiscStats(**current))
    return out


# --------------------------------------------------------------------------- #
# iSCSI
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class IscsiSession:
    sid: int
    portal: str
    target_iqn: str


_SESSION_RE = re.compile(r"^tcp: \[(?P<sid>\d+)\] (?P<portal>[\d.:\[\]a-f]+),\d+ (?P<iqn>\S+)")


def parse_iscsi_sessions(text: str) -> list[IscsiSession]:
    """Разбирает ``iscsiadm -m session``."""
    out: list[IscsiSession] = []
    for line in text.splitlines():
        if m := _SESSION_RE.match(line.strip()):
            out.append(IscsiSession(int(m["sid"]), m["portal"], m["iqn"]))
    return out


def parse_iscsi_session_detail(text: str) -> dict[str, str]:
    """Извлекает поля состояния из ``iscsiadm -m session -r <sid> -P 3``."""
    fields: dict[str, str] = {}
    patterns = {
        "session_state": r"iSCSI Session State:\s*(\S+)",
        "connection_state": r"iSCSI Connection State:\s*(.+)",
        "internal_state": r"Internal iscsid Session State:\s*(.+)",
        "attached_disk": r"Attached scsi disk (\S+)",
        "disk_state": r"Attached scsi disk \S+\s+State:\s*(\S+)",
    }
    for key, pattern in patterns.items():
        if m := re.search(pattern, text):
            fields[key] = m.group(1).strip()
    return fields


# --------------------------------------------------------------------------- #
# Текстовый формат Prometheus (/metrics в storage-agent)
# --------------------------------------------------------------------------- #


def parse_prometheus(text: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name, _, value = line.rpartition(" ")
        try:
            out[name] = float(value)
        except ValueError:
            continue
    return out
