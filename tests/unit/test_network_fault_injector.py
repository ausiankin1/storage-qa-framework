"""Построение команд внесения сбоев и защитные механизмы (без root и без сети)."""

from __future__ import annotations

from typing import Any

import pytest

from storage_qa_framework.core.executor import DryRunExecutor
from storage_qa_framework.core.network_fault_injector import (
    FaultInjectionError,
    NetemSpec,
    NetworkFaultInjector,
    TrafficSelector,
)

DATA_IP, MGMT_IP = "172.31.0.10", "172.30.0.10"


def responder(cmd: str) -> tuple[int, str, str]:
    if cmd.startswith("ip -o route get"):
        ip = cmd.split()[-1].strip("'")
        dev = "eth1" if ip.startswith("172.31.") else "eth0"
        return 0, f"{ip} dev {dev} src 172.x.0.20 uid 0 \\    cache", ""
    if cmd == "cat /proc/net/snmp":
        return 0, "Tcp: RetransSegs OutSegs InErrs OutRsts\nTcp: 10 1000 0 1\n", ""
    return 0, "", ""


@pytest.fixture
def dry() -> DryRunExecutor:
    return DryRunExecutor(responder=responder)


@pytest.fixture
def injector(dry: DryRunExecutor) -> NetworkFaultInjector:
    return NetworkFaultInjector(dry, protected_ips=(MGMT_IP,))


def test_netem_spec_args() -> None:
    spec = NetemSpec(delay_ms=200, jitter_ms=50, delay_correlation_pct=25, loss_pct=15, loss_correlation_pct=25,
                     reorder_pct=10, rate="10mbit")
    assert spec.args() == ("delay 200ms 50ms 25% distribution normal loss 15% 25% reorder 10% rate 10mbit")


@pytest.mark.parametrize("kwargs", [{"loss_pct": 101}, {"reorder_pct": 5}, {"jitter_ms": 5}, {}])
def test_netem_spec_validation(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        NetemSpec(**kwargs).args()


def test_scoped_netem_builds_prio_filter_and_cleans_up(injector: NetworkFaultInjector, dry: DryRunExecutor) -> None:
    sel = TrafficSelector(dst_ip=DATA_IP, dst_port=3260)
    with injector.packet_loss(15, sel) as fault:
        assert fault in injector.active
    cmds = [c for c in dry.commands if c.startswith("tc ")]
    assert cmds[0] == "tc qdisc replace dev eth1 root handle 1: prio bands 4 priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1"
    assert cmds[1] == "tc qdisc replace dev eth1 parent 1:4 handle 40: netem loss 15%"
    assert cmds[2] == ("tc filter add dev eth1 parent 1:0 protocol ip prio 1 u32 match ip dst 172.31.0.10/32 "
                       "match ip protocol 6 0xff match ip dport 3260 0xffff flowid 1:4")
    assert cmds[-1] == "tc qdisc del dev eth1 root 2>/dev/null || true"
    assert injector.active == []


def test_unscoped_fault_on_control_plane_interface_is_refused(injector: NetworkFaultInjector) -> None:
    with pytest.raises(FaultInjectionError, match="control plane"):
        injector.apply_netem(NetemSpec(delay_ms=100), interface="eth0")
    with pytest.raises(FaultInjectionError):
        injector.link_flap("eth0", 5)


def test_unscoped_fault_on_data_interface_is_allowed(injector: NetworkFaultInjector, dry: DryRunExecutor) -> None:
    injector.apply_netem(NetemSpec(delay_ms=100), interface="eth1")
    assert "tc qdisc replace dev eth1 root netem delay 100ms" in dry.commands


def test_full_partition_from_control_peer_refused_but_port_scoped_allowed(injector: NetworkFaultInjector,
                                                                          dry: DryRunExecutor) -> None:
    with pytest.raises(FaultInjectionError):
        injector.partition(MGMT_IP)
    faults = injector.partition(MGMT_IP, ports=(8080,))
    assert len(faults) == 2
    assert any("-I OUTPUT -d 172.30.0.10 -p tcp --dport 8080 -j DROP -m comment --comment storage-qa-fault" in c
               for c in dry.commands)


def test_iptables_rules_are_tagged_and_reversible(injector: NetworkFaultInjector, dry: DryRunExecutor) -> None:
    fault = injector.reset_tcp_port(2049, DATA_IP)
    insert = dry.commands[-1]
    assert insert == ("iptables -w 5 -I OUTPUT -p tcp -d 172.31.0.10 --dport 2049 -j REJECT --reject-with "
                      "tcp-reset -m comment --comment storage-qa-fault")
    injector.remove(fault)
    assert dry.commands[-1].startswith("iptables -w 5 -D OUTPUT -p tcp -d 172.31.0.10 --dport 2049")


def test_dead_man_switch_runs_undo_on_node(injector: NetworkFaultInjector, dry: DryRunExecutor) -> None:
    dry._responder = lambda c: (0, "4242\n", "") if "nohup" in c else responder(c)  # type: ignore[method-assign]
    fault = injector.drop_tcp_port(3260, DATA_IP)
    pid = injector.schedule_heal([fault], after_s=10)
    assert pid == 4242
    assert "sleep 10; iptables -w 5 -D OUTPUT" in dry.commands[-1]


def test_clear_all_sweeps_tagged_leftovers(injector: NetworkFaultInjector, dry: DryRunExecutor) -> None:
    injector.clear_all(interfaces=("eth1",))
    assert "tc qdisc del dev eth1 root 2>/dev/null || true" in dry.commands
    assert any("grep -- '--comment storage-qa-fault'" in c for c in dry.commands)


def test_tcp_delta(injector: NetworkFaultInjector) -> None:
    with injector.tcp_delta() as d:
        pass
    assert d.delta.retrans_segs == 0 and d.before is not None
