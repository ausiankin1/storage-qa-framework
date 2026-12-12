"""Парсеры проверяются на сохранённом выводе реальных утилит."""

from __future__ import annotations

import json

import pytest

from storage_qa_framework.utils.parsers import (
    parse_df,
    parse_dmesg,
    parse_fio_json,
    parse_iostat_json,
    parse_iscsi_session_detail,
    parse_iscsi_sessions,
    parse_lsblk_json,
    parse_proc_net_snmp,
    parse_prometheus,
    parse_ss_retrans,
    parse_tc_qdisc,
)

FIO_JSON = {
    "fio version": "fio-3.35",
    "jobs": [{
        "jobname": "perf-randrw", "error": 0, "verify_errors": 0,
        "read": {"io_bytes": 1048576, "bw": 2048.5, "iops": 512.1,
                 "clat_ns": {"mean": 1500000.0, "percentile": {"99.000000": 8_000_000, "99.900000": 12_000_000}}},
        "write": {"io_bytes": 524288, "bw": 1024.0, "iops": 256.0,
                  "clat_ns": {"mean": 2500000.0, "percentile": {"99.000000": 16_000_000}}},
    }],
}


def test_parse_fio_json_skips_leading_warnings() -> None:
    text = "fio: note: both iodepth >= 1 and synchronous I/O engine are selected\n" + json.dumps(FIO_JSON)
    r = parse_fio_json(text)
    assert r.ok and r.job_name == "perf-randrw"
    assert r.total_iops == pytest.approx(768.1)
    assert r.read.clat_p99_us == 8000 and r.write.clat_p99_us == 16000
    assert r.read.clat_mean_us == 1500


def test_parse_fio_json_reports_verify_errors() -> None:
    bad = json.loads(json.dumps(FIO_JSON))
    bad["jobs"][0]["error"] = 84
    bad["jobs"][0]["verify_errors"] = 3
    r = parse_fio_json(json.dumps(bad))
    assert not r.ok and r.error == 84 and r.verify_errors == 3


def test_parse_fio_json_without_json_raises() -> None:
    with pytest.raises(ValueError):
        parse_fio_json("fio: failed to parse bs=abc\n")


def test_parse_df() -> None:
    text = ("Filesystem 1-blocks Used Available Capacity Mounted on\n"
            "/dev/mapper/vg_storage-qa--1 30392320 30392320 0 100% /mnt/qa/qa-1-local\n")
    (row,) = parse_df(text)
    assert row.use_pct == 100 and row.avail_bytes == 0 and row.mountpoint == "/mnt/qa/qa-1-local"
    assert row.free_pct == 0


def test_parse_lsblk_json_nested() -> None:
    text = json.dumps({"blockdevices": [{"name": "loop0", "path": "/dev/loop0", "size": 1073741824, "type": "loop",
                                         "fstype": "LVM2_member", "mountpoint": None, "children": [
                                             {"name": "vg_storage-nfs_share", "size": "268435456", "type": "lvm",
                                              "fstype": "ext4", "mountpoint": "/exports/share"}]}]})
    (dev,) = parse_lsblk_json(text)
    assert dev.size_bytes == 1 << 30
    assert dev.children[0].mountpoint == "/exports/share" and dev.children[0].path == "/dev/vg_storage-nfs_share"


def test_parse_dmesg_iso_and_monotonic() -> None:
    text = ("2026-12-12T10:00:01,123456+00:00 STORAGE-QA-MARK abc test\n"
            "[ 1234.567890] sd 2:0:0:1: [sdb] tag#3 FAILED Result: hostbyte=DID_TRANSPORT_DISRUPTED\n"
            "plain continuation line\n")
    entries = parse_dmesg(text)
    assert [e.timestamp for e in entries] == ["2026-12-12T10:00:01,123456+00:00", "1234.567890", ""]
    assert entries[1].message.startswith("sd 2:0:0:1")


def test_parse_iostat_json() -> None:
    text = json.dumps({"sysstat": {"hosts": [{"statistics": [
        {"disk": [{"disk_device": "dm-3", "r/s": 0.0, "w/s": 812.0, "rkB/s": 0.0, "wkB/s": 3248.0,
                   "aqu-sz": 7.9, "util": 99.2}]},
        {"disk": [{"disk_device": "dm-3", "r/s": 1.0, "w/s": 0.0, "util": 0.5}]},
    ]}]}})
    samples = parse_iostat_json(text)
    assert len(samples) == 2 and samples[0][0].writes_per_s == 812 and samples[0][0].util_pct == 99.2


def test_parse_proc_net_snmp() -> None:
    text = ("Ip: Forwarding DefaultTTL\nIp: 1 64\n"
            "Tcp: RtoAlgorithm RtoMin RtoMax MaxConn ActiveOpens PassiveOpens AttemptFails EstabResets "
            "CurrEstab InSegs OutSegs RetransSegs InErrs OutRsts InCsumErrors\n"
            "Tcp: 1 200 120000 -1 10 2 0 0 3 5000 4800 37 0 4 0\n")
    tcp = parse_proc_net_snmp(text)
    assert tcp["RetransSegs"] == 37 and tcp["OutSegs"] == 4800 and tcp["MaxConn"] == -1


def test_parse_ss_retrans() -> None:
    text = ("ESTAB 0 0 172.31.0.20:51234 172.31.0.10:3260\n\t cubic rto:408 retrans:0/12 rtt:4.1/2\n"
            "ESTAB 0 0 172.31.0.20:51236 172.31.0.10:2049\n\t cubic retrans:1/3\n")
    assert parse_ss_retrans(text) == 15


def test_parse_tc_qdisc_scoped_netem() -> None:
    text = (
        "qdisc prio 1: root refcnt 2 bands 4 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1\n"
        " Sent 9876543 bytes 7000 pkt (dropped 0, overlimits 0 requeues 0)\n"
        "qdisc netem 40: parent 1:4 limit 1000 loss 15% 25%\n"
        " Sent 1234567 bytes 900 pkt (dropped 141, overlimits 0 requeues 0)\n"
    )
    prio, netem = parse_tc_qdisc(text)
    assert prio.kind == "prio" and prio.parent == "root"
    assert netem.kind == "netem" and netem.parent == "1:4" and netem.dropped == 141 and "loss 15%" in netem.params


def test_parse_iscsi_sessions_and_detail() -> None:
    sessions = parse_iscsi_sessions(
        "tcp: [3] 172.31.0.10:3260,1 iqn.2026-12.lab.storageqa:qa-1a2b3c4d-42 (non-flash)\n")
    assert sessions[0].sid == 3 and sessions[0].target_iqn.endswith("qa-1a2b3c4d-42")
    detail = parse_iscsi_session_detail(
        "\t\tiSCSI Connection State: LOGGED IN\n\t\tiSCSI Session State: LOGGED_IN\n"
        "\t\tInternal iscsid Session State: NO CHANGE\n"
        "\t\t\tAttached scsi disk sdb\t\tState: running\n")
    assert detail == {"session_state": "LOGGED_IN", "connection_state": "LOGGED IN",
                      "internal_state": "NO CHANGE", "attached_disk": "sdb", "disk_state": "running"}


def test_parse_prometheus() -> None:
    m = parse_prometheus('# TYPE x gauge\nstorage_agent_up 1\n'
                         'storage_agent_operations_total{op="create",outcome="error"} 3\n')
    assert m["storage_agent_up"] == 1
    assert m['storage_agent_operations_total{op="create",outcome="error"}'] == 3
