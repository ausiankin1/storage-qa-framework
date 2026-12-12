"""Бизнес-логика и HTTP API storage-agent в одном процессе с поддельным бэкендом LVM/tgt.

Запускаются на любом ноутбуке (без root и модулей ядра) и фиксируют BUG-1427
на unit-уровне; системная регрессия находится в
``tests/test_io_and_load.py::test_resize_under_active_io_does_not_leak_volume_lock``.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from storage_qa_framework.core.agent_client import AgentClient

AGENT_PATH = Path(__file__).resolve().parents[2] / "docker/storage-target/storage-agent/storage_agent.py"


@pytest.fixture(scope="module")
def sa() -> ModuleType:
    spec = importlib.util.spec_from_file_location("storage_agent", AGENT_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["storage_agent"] = module
    spec.loader.exec_module(module)
    return module


class FakeBackend:
    """Эмулирует результаты команд lvcreate/lvextend/lvs/vgs/lvremove/tgtadm/mkfs."""

    VG_SIZE = 3 * 1024**3

    def __init__(self) -> None:
        self.lvs: dict[str, int] = {}
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str], *, timeout: float = 60.0,
                 check: bool = True) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        args = [a for a in cmd if a != "--config" and not a.startswith("activation{")]
        out = ""
        name = args[0]
        if name == "lvcreate":
            self.lvs[args[args.index("-n") + 1]] = int(args[args.index("-L") + 1].rstrip("M"))
        elif name == "lvextend":
            self.lvs[args[-1].split("/")[1]] = int(args[args.index("-L") + 1].rstrip("M"))
        elif name == "lvremove":
            self.lvs.pop(args[-1].split("/")[1], None)
        elif name == "lvs":
            out = f"  {self.lvs[args[-1].split('/')[1]]}.00\n"
        elif name == "vgs":
            used = sum(self.lvs.values()) * 1024**2
            out = f"  {self.VG_SIZE} {self.VG_SIZE - used}\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def ran(self, binary: str) -> bool:
        return any(c[0] == binary for c in self.calls)


@pytest.fixture
def backend(sa: ModuleType, monkeypatch: pytest.MonkeyPatch) -> FakeBackend:
    fake = FakeBackend()
    monkeypatch.setattr(sa, "run", fake)
    monkeypatch.setattr(sa, "lvm", lambda *a, **kw: fake(list(a), **kw))
    monkeypatch.setattr(sa.VolumeService, "_prepare_new_lv", lambda self, path: None)  # здесь нет узлов /dev
    return fake


def make_service(sa: ModuleType, tmp_path: Path, *, patched: bool) -> Any:
    cfg = replace(sa.AgentConfig(), state_file=str(tmp_path / "state.json"), lock_dir=str(tmp_path / "locks"),
                  log_file=str(tmp_path / "agent.log"), quiesce_timeout_s=0.3, quiesce_idle_window_s=0.01,
                  kmsg_logging=False, patch_bug_1427=patched, iscsi_enabled=True)
    return sa.VolumeService(cfg)


@pytest.mark.parametrize("patched", [False, True], ids=["buggy-build", "patched-build"])
def test_resize_quiesce_timeout_lock_handling(
    sa: ModuleType, backend: FakeBackend, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patched: bool,
) -> None:
    svc = make_service(sa, tmp_path, patched=patched)
    svc.create_volume({"name": "vol-a", "size_mb": 128, "fs": "none"})
    monkeypatch.setattr(sa, "io_is_active", lambda *_: True)  # LUN под постоянным вводом-выводом

    with pytest.raises(sa.QuiesceTimeout):
        svc.resize_volume("vol-a", {"size_mb": 192})

    leaked = "vol-a" in svc.locks.list()
    drift = backend.lvs["vol-a"] != svc.volumes["vol-a"].size_mb
    if patched:
        assert not leaked and not drift
        svc.delete_volume("vol-a")
    else:
        # Документирует намеренный дефект: блокировка утекла И метаданные разошлись.
        assert leaked and drift
        with pytest.raises(sa.LockedError):
            svc.delete_volume("vol-a")


def test_lock_manager_is_exclusive_and_reports_holder(sa: ModuleType, tmp_path: Path) -> None:
    locks = sa.VolumeLockManager(str(tmp_path / "locks"))
    locks.acquire("v1", "resize")
    with pytest.raises(sa.LockedError) as exc:
        locks.acquire("v1", "delete")
    assert exc.value.details["holder"]["op"] == "resize"
    locks.release("v1")
    locks.acquire("v1", "delete")


def test_state_survives_service_restart(sa: ModuleType, backend: FakeBackend, tmp_path: Path) -> None:
    svc = make_service(sa, tmp_path, patched=True)
    svc.create_volume({"name": "persist-me", "size_mb": 64, "fs": "ext4"})
    reborn = make_service(sa, tmp_path, patched=True)
    assert reborn.volumes["persist-me"].size_mb == 64
    assert reborn.volumes["persist-me"].iqn.endswith(":persist-me")


@pytest.mark.parametrize(
    ("payload", "error"),
    [({"name": "A", "size_mb": 64}, "ValidationError"),
     ({"name": "ok-name", "size_mb": 2}, "ValidationError"),
     ({"name": "ok-name", "size_mb": 64, "fs": "xfs"}, "ValidationError"),
     ({"name": "ok-name", "size_mb": 4000}, "InsufficientStorageError")],
)
def test_create_validation(sa: ModuleType, backend: FakeBackend, tmp_path: Path, payload: dict[str, Any],
                           error: str) -> None:
    svc = make_service(sa, tmp_path, patched=True)
    with pytest.raises(getattr(sa, error)):
        svc.create_volume(payload)
    assert not backend.ran("lvcreate")
    assert svc.locks.list() == {}


# --------------------------------------------------------------------------- #
# HTTP API целиком (настоящий поток сервера + AgentClient фреймворка)
# --------------------------------------------------------------------------- #


@pytest.fixture
def api(sa: ModuleType, backend: FakeBackend, tmp_path: Path) -> Iterator[AgentClient]:
    import socketserver
    from http.server import ThreadingHTTPServer

    class FastServer(ThreadingHTTPServer):
        def server_bind(self) -> None:  # пропускаем getfqdn(): на некоторых ноутбуках медленный обратный DNS
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = "127.0.0.1", self.server_address[1]

    svc = make_service(sa, tmp_path, patched=False)
    server = FastServer(("127.0.0.1", 0), sa.make_handler(svc))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield AgentClient(f"http://127.0.0.1:{server.server_address[1]}", timeout=10)
    server.shutdown()
    server.server_close()


def test_http_api_lifecycle_and_errors(api: AgentClient) -> None:
    created = api.create_volume("api-vol", 64).expect(201).json
    assert created["iqn"].endswith(":api-vol") and created["locked"] is False
    assert api.create_volume("api-vol", 64).status == 409
    assert api.create_raw(raw_body=b"{oops").json["error"] == "validation_error"
    assert api.resize_volume("api-vol", 32).status == 400
    assert api.resize_volume("api-vol", 96).expect(200).json["size_mb"] == 96
    assert api.get_volume("nope").status == 404
    metrics = api.metrics()
    assert metrics['storage_agent_operations_total{op="create",outcome="ok"}'] == 1
    assert api.delete_volume("api-vol").status == 200
    assert api.list_volumes() == []


def test_http_request_id_is_echoed(api: AgentClient) -> None:
    resp = api.get_volume("missing")
    assert re.fullmatch(r"[0-9a-f]{12}", resp.request_id)
    assert resp.json["request_id"] == resp.request_id
