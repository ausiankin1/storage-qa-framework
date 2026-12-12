"""Отрисовка CLI для FioJob, разбор Volume и проверки целостности с dry-run исполнителем."""

from __future__ import annotations

import pytest

from storage_qa_framework.core.executor import DryRunExecutor
from storage_qa_framework.core.storage_manager import FioJob, LinuxStorageOps, Volume, unique_name
from storage_qa_framework.exceptions import CommandError, DataIntegrityError


def test_fio_job_cli_with_verify_and_time_based() -> None:
    cli = FioJob(name="x", rw="randwrite", bs="4k", size="32M", directory="/mnt/qa/v", numjobs=4,
                 runtime_s=10, verify="sha256").to_cli(output="/tmp/out.json")
    for token in ("--name=x", "--rw=randwrite", "--numjobs=4", "--directory=/mnt/qa/v", "--runtime=10",
                  "--time_based", "--verify=sha256", "--do_verify=1", "--verify_fatal=1", "--verify_backlog=512",
                  "--output=/tmp/out.json", "--group_reporting", "--output-format=json", "--direct=1"):
        assert token in cli.split(), token


def test_fio_job_without_verify_has_no_verify_flags() -> None:
    cli = FioJob(name="p", filename="/dev/sdb").to_cli()
    assert "--verify" not in cli and "--filename=/dev/sdb" in cli and "--time_based" not in cli


def test_volume_from_api() -> None:
    v = Volume.from_api({"name": "qa-1", "size_mb": 64, "fs": "ext4", "export": "iscsi",
                         "lv_path": "/dev/vg_storage/qa-1", "iqn": "iqn.x:qa-1", "tid": 2, "locked": True})
    assert v.tid == 2 and v.locked and v.sessions == 0


def test_unique_name_matches_agent_naming_rules() -> None:
    import re

    names = {unique_name() for _ in range(200)}
    assert len(names) == 200
    assert all(re.match(r"^[a-z0-9][a-z0-9-]{1,31}$", n) for n in names)


def test_verify_checksum_detects_corruption() -> None:
    ex = DryRunExecutor(responder=lambda c: (0, "deadbeef  /mnt/f\n", "") if c.startswith("sha256sum") else (0, "", ""))
    ops = LinuxStorageOps(ex)
    ops.verify_checksum("/mnt/f", "deadbeef")
    with pytest.raises(DataIntegrityError, match="mismatch"):
        ops.verify_checksum("/mnt/f", "cafebabe")


def test_run_fio_without_json_raises_command_error() -> None:
    ex = DryRunExecutor(responder=lambda c: (1, "", "fio: invalid bs"))
    with pytest.raises(CommandError, match="no parsable JSON"):
        LinuxStorageOps(ex).run_fio(FioJob(name="bad", bs="abc"))
