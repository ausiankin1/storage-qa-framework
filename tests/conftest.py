"""Подключение PyTest для фреймворка тестирования СХД.

* опции CLI (``--target-host``, ``--ssh-user`` ...) с запасными переменными окружения
* лениво создаваемые сессионные фикстуры для SSH, API агента, хранилища, S3
* проверка возможностей ``@pytest.mark.requires(...)`` с точными причинами пропуска
* метки в логе ядра для каждого теста и автоматическая диагностика при падении
* очистка в teardown: тома/сбои каждого теста + страховка уровня сессии
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable, Generator, Iterator
from pathlib import Path
from typing import Any

import pytest

from storage_qa_framework.config import FrameworkConfig, PerfThresholds, load_thresholds, resolve
from storage_qa_framework.core.agent_client import AgentClient
from storage_qa_framework.core.capabilities import Capabilities, probe
from storage_qa_framework.core.diagnostics import DiagnosticsCollector
from storage_qa_framework.core.executor import CommandExecutor, LocalExecutor
from storage_qa_framework.core.network_fault_injector import NetworkFaultInjector, PacketCapture
from storage_qa_framework.core.object_storage import S3Client, S3Settings
from storage_qa_framework.core.ssh_client import KernelLog, ServiceManager, SSHClient, SSHConfig
from storage_qa_framework.core.storage_manager import StorageManager, Volume, unique_name
from storage_qa_framework.utils.retry import wait_until

LOG = logging.getLogger("storage-qa")

# Фикстуры, означающие «этот тест работает с SUT» (действуют диагностика и метки kmsg).
SUT_FIXTURES = {"target_ssh", "agent", "storage", "volume_factory", "fault_injector", "s3"}

# Объекты уровня сессии, которые должна убрать страховка в конце сессии.
_SESSION: dict[str, Any] = {}

STASH_PCAPS = pytest.StashKey[list[tuple[CommandExecutor, str]]]()
STASH_EXTRA = pytest.StashKey[dict[str, Callable[[], str]]]()
STASH_COLLECT = pytest.StashKey[Callable[[], None]]()
STASH_DIAG_DIR = pytest.StashKey[Path]()


# Опции CLI (--target-host, --ssh-user, ...) находятся в storage_qa_framework/pytest_plugin.py,
# загружаются через `-p` в addopts pyproject, поэтому известны до обнаружения conftest.


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/unit/" in item.nodeid or item.nodeid.startswith("unit/"):
            item.add_marker(pytest.mark.unit)
    # Аудиты уровня сессии (например, «нет ошибок ядра с начала прогона») должны идти последними.
    items.sort(key=lambda it: it.get_closest_marker("order_last") is not None)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Generator[None, Any, None]:
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{report.when}", report)
    if report.when == "call":
        for mark in item.iter_markers("bug"):
            report.user_properties.append(("bug", mark.args[0]))
    # Собираем диагностику *сейчас*: падение известно, но ни одна фикстура ещё не очищена,
    # поэтому утёкшие блокировки, тома, монтирования и активные сетевые сбои ещё на месте.
    if report.failed and report.when in ("setup", "call") and STASH_DIAG_DIR not in item.stash:
        collect = item.stash.get(STASH_COLLECT, None)
        if collect is not None:
            collect()


def _failed(node: pytest.Item) -> bool:
    return any(getattr(getattr(node, f"rep_{w}", None), "failed", False) for w in ("setup", "call"))


# =============================================================================
# Фикстуры сессии (создаются лениво: unit-тесты никогда не трогают SUT)
# =============================================================================


@pytest.fixture(scope="session")
def framework_config(pytestconfig: pytest.Config) -> FrameworkConfig:
    o = pytestconfig.getoption
    return FrameworkConfig(
        target_host=o("--target-host"), target_data_host=o("--target-data-host"),
        ssh_user=o("--ssh-user"), ssh_password=o("--ssh-password"), ssh_key=o("--ssh-key"),
        ssh_port=o("--ssh-port"), client_host=o("--client-host"), agent_port=o("--agent-port"),
        s3_endpoint=o("--s3-endpoint"), s3_access_key=o("--s3-access-key"), s3_secret_key=o("--s3-secret-key"),
        artifacts_dir=Path(o("--artifacts-dir")), perf_profile=o("--perf-profile"),
        win_host=o("--win-host"), win_user=o("--win-user"), win_password=o("--win-password"),
    )


@pytest.fixture(scope="session")
def thresholds(framework_config: FrameworkConfig) -> PerfThresholds:
    return load_thresholds(framework_config.perf_profile)


def _ssh(cfg: FrameworkConfig, host: str) -> SSHClient:
    return SSHClient(SSHConfig(host=host, user=cfg.ssh_user, password=cfg.ssh_password,
                               key_filename=cfg.ssh_key, port=cfg.ssh_port)).connect()


@pytest.fixture(scope="session")
def target_ssh(framework_config: FrameworkConfig) -> Iterator[SSHClient]:
    client = _ssh(framework_config, framework_config.target_host)
    _SESSION["target_ssh"] = client
    yield client
    client.close()


@pytest.fixture(scope="session")
def client_exec(framework_config: FrameworkConfig) -> Iterator[CommandExecutor]:
    if framework_config.client_host == "local":
        executor: CommandExecutor = LocalExecutor(host="client(local)")
    else:
        executor = _ssh(framework_config, framework_config.client_host)
    yield executor
    executor.close()


@pytest.fixture(scope="session")
def agent(framework_config: FrameworkConfig) -> AgentClient:
    client = AgentClient(framework_config.agent_url)
    wait_until(lambda: client.health(timeout=5).status == 200, timeout=120, interval=2,
               description=f"storage-agent healthy at {framework_config.agent_url}", swallow=(Exception,))
    return client


@pytest.fixture(scope="session")
def storage(agent: AgentClient, target_ssh: SSHClient, client_exec: CommandExecutor,
            framework_config: FrameworkConfig) -> StorageManager:
    manager = StorageManager(agent, target_ssh, client_exec, data_ip=framework_config.target_data_ip)
    _SESSION["storage"] = manager
    leftovers = manager.force_cleanup()
    if leftovers:
        LOG.warning("removed %d volume(s) left over from an earlier run: %s", len(leftovers), leftovers)
    return manager


@pytest.fixture(scope="session")
def s3(framework_config: FrameworkConfig) -> S3Client:
    return S3Client(S3Settings(framework_config.s3_endpoint, framework_config.s3_access_key,
                               framework_config.s3_secret_key))


@pytest.fixture(scope="session")
def caps(client_exec: CommandExecutor, target_ssh: SSHClient, framework_config: FrameworkConfig) -> Capabilities:
    s3_ok = client_exec.run(f"curl -fsS -m 5 {framework_config.s3_endpoint}/healthz", timeout=15).ok
    capabilities = probe(client_exec, target_ssh, s3_reachable=s3_ok)
    (framework_config.artifacts_dir / "capabilities.txt").write_text(capabilities.summary() + "\n")
    return capabilities


@pytest.fixture(scope="session")
def kernel_log(target_ssh: SSHClient) -> KernelLog:
    return KernelLog(target_ssh)


@pytest.fixture(scope="session")
def session_kmsg_marker(kernel_log: KernelLog) -> str:
    return kernel_log.mark("session-start")


@pytest.fixture(scope="session")
def services(target_ssh: SSHClient) -> ServiceManager:
    return ServiceManager(target_ssh)


@pytest.fixture(scope="session")
def diagnostics(target_ssh: SSHClient, client_exec: CommandExecutor, agent: AgentClient,
                framework_config: FrameworkConfig) -> DiagnosticsCollector:
    return DiagnosticsCollector(target_ssh, client_exec, agent, framework_config.artifacts_dir)


# =============================================================================
# Обвязка каждого теста (autouse)
# =============================================================================


@pytest.fixture(autouse=True)
def _enforce_requirements(request: pytest.FixtureRequest) -> None:
    needed = [name for mark in request.node.iter_markers("requires") for name in mark.args]
    if not needed:
        return
    capabilities: Capabilities = request.getfixturevalue("caps")
    missing = capabilities.missing(*needed)
    if missing:
        pytest.skip(f"environment lacks capability: {', '.join(missing)} ({capabilities.summary()})")


@pytest.fixture(autouse=True)
def _sut_test_context(request: pytest.FixtureRequest) -> Iterator[None]:
    """Метка kmsg перед каждым тестом с SUT; полная диагностика после падения."""
    item = request.node
    if not SUT_FIXTURES & set(getattr(item, "fixturenames", ())):
        yield
        return
    started = time.time()
    marker: str | None = None
    try:
        request.getfixturevalue("session_kmsg_marker")  # первый тест с SUT задаёт точку отсчёта для аудита всей сессии
        marker = request.getfixturevalue("kernel_log").mark(item.name)
    except Exception as exc:  # noqa: BLE001 - SUT down: let the test itself report it
        LOG.warning("could not place kmsg marker: %s", exc)
    item.stash[STASH_PCAPS] = []
    item.stash[STASH_EXTRA] = {}
    item.user_properties.append(("kmsg_marker", marker or ""))
    collector: DiagnosticsCollector | None = None
    if not request.config.getoption("--no-diagnostics"):
        try:
            collector = request.getfixturevalue("diagnostics")
        except Exception as exc:  # noqa: BLE001
            LOG.warning("diagnostics unavailable: %s", exc)

    def collect_now() -> None:  # вызывается из pytest_runtest_makereport при падении
        if collector is None:
            return
        try:
            path = collector.collect(item.nodeid, started, marker, extra=item.stash[STASH_EXTRA])
            item.stash[STASH_DIAG_DIR] = path
            item.user_properties.append(("diagnostics", str(path)))
        except Exception as exc:  # noqa: BLE001
            LOG.error("diagnostics collection failed for %s: %s", item.nodeid, exc)

    item.stash[STASH_COLLECT] = collect_now
    yield
    # pcap появляются только после того, как фикстура захвата остановит tcpdump (teardown).
    if collector is not None and STASH_DIAG_DIR in item.stash and item.stash[STASH_PCAPS]:
        collector.attach_pcaps(item.stash[STASH_DIAG_DIR], item.stash[STASH_PCAPS])


# =============================================================================
# Фикстуры ресурсов с очисткой в teardown
# =============================================================================


@pytest.fixture
def volume_factory(storage: StorageManager, request: pytest.FixtureRequest) -> Iterator[Callable[..., Volume]]:
    """Создаёт тома, принадлежащие тесту; каждый удаляется в teardown."""
    created: list[str] = []

    def make(size_mb: int = 64, fs: str = "ext4", export: str = "iscsi", name: str | None = None) -> Volume:
        vol = storage.provision_volume(name or unique_name(), size_mb, fs=fs, export=export)
        created.append(vol.name)
        return vol

    yield make
    if request.config.getoption("--keep-volumes"):
        LOG.warning("--keep-volumes: leaving %s", created)
        return
    for name in reversed(created):
        storage.delete_volume_best_effort(name)


@pytest.fixture(params=["local", pytest.param("iscsi", marks=pytest.mark.requires("iscsi"))])
def access_path(request: pytest.FixtureRequest) -> str:
    """Запускает тест на томе как напрямую на узле хранения, так и через iSCSI."""
    return str(request.param)


@pytest.fixture
def fault_injector(client_exec: CommandExecutor, framework_config: FrameworkConfig,
                   request: pytest.FixtureRequest, caps: Capabilities) -> Iterator[NetworkFaultInjector]:
    """Инжектор сбоев на стороне клиента; защищает плоскость управления, всегда восстанавливает сеть, снимает трафик."""
    injector = NetworkFaultInjector(client_exec, protected_ips=(framework_config.target_mgmt_ip,))
    _SESSION["injector"] = injector
    injector.clear_all()  # убираем остатки ранее упавшего прогона
    data_iface = injector.interface_for(framework_config.target_data_ip)
    capture: PacketCapture | None = None
    if caps.tcpdump:
        capture = PacketCapture(client_exec, data_iface,
                                f"host {framework_config.target_data_ip} or host {resolve('s3-data')}").start()
    # Вычисляется в момент падения, пока сбой ещё применён.
    request.node.stash.setdefault(STASH_EXTRA, {})["33_client_network_under_fault.txt"] = injector.snapshot
    yield injector
    injector.clear_all(interfaces=(data_iface,))
    if capture:
        capture.stop()
        if _failed(request.node):
            request.node.stash.setdefault(STASH_PCAPS, []).extend((client_exec, f) for f in capture.files())
        else:
            capture.cleanup()


@pytest.fixture
def data_iface(fault_injector: NetworkFaultInjector, framework_config: FrameworkConfig) -> str:
    return fault_injector.interface_for(framework_config.target_data_ip)


@pytest.fixture
def s3_bucket(s3: S3Client) -> Iterator[str]:
    bucket = f"qa-{uuid.uuid4().hex[:10]}"
    s3.ensure_bucket(bucket)
    yield bucket
    try:
        s3.delete_bucket(bucket)
    except Exception as exc:  # noqa: BLE001
        LOG.warning("could not delete bucket %s: %s", bucket, exc)


@pytest.fixture
def perf_recorder(framework_config: FrameworkConfig, request: pytest.FixtureRequest,
                  record_property: Callable[[str, object], None]) -> Callable[[str, float], None]:
    """Записывает метрики производительности в свойства JUnit и artifacts/perf/*.json (графики трендов в CI)."""
    out = framework_config.artifacts_dir / "perf"
    out.mkdir(parents=True, exist_ok=True)
    metrics: dict[str, float] = {}

    def record(name: str, value: float) -> None:
        metrics[name] = round(value, 3)
        record_property(name, round(value, 3))
        safe = request.node.name.replace("/", "_").replace("[", "_").replace("]", "")
        (out / f"{safe}.json").write_text(json.dumps(metrics, indent=2))

    return record


# =============================================================================
# Страховка уровня сессии
# =============================================================================


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    injector: NetworkFaultInjector | None = _SESSION.get("injector")
    if injector:
        try:
            injector.clear_all()
        except Exception as exc:  # noqa: BLE001
            LOG.error("session cleanup: could not clear network faults: %s", exc)
    storage: StorageManager | None = _SESSION.get("storage")
    if storage and not session.config.getoption("--keep-volumes"):
        try:
            removed = storage.force_cleanup()
            if removed:
                LOG.warning("session cleanup removed leaked volumes: %s", removed)
        except Exception as exc:  # noqa: BLE001
            LOG.error("session cleanup failed: %s", exc)
