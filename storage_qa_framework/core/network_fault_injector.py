"""Внесение сетевых сбоев уровней OSI L2-L4 через Linux ``tc``/``netem``, ``iptables`` и ``ip link``.

Сбои и механизмы:

* задержка / джиттер (L3): ``tc ... netem delay 200ms 50ms distribution normal``
* потеря пакетов (L3): ``netem loss 15% 25%`` (корреляция в духе модели Гилберта)
* дублирование / повреждение (L3): ``netem duplicate`` / ``netem corrupt``
* переупорядочивание (L3): ``netem delay .. reorder 25% 50%``
* ограничение полосы (L3): ``netem rate 10mbit``
* «чёрная дыра» на TCP-порту (L4): ``iptables -j DROP`` (узел видит таймауты, TCP повторяет передачу)
* сброс на TCP-порту (L4): ``iptables -j REJECT --reject-with tcp-reset``
* разделение сети (L3): ``iptables`` DROP на вход и выход для IP узла
* флап линка (L2): ``ip link set dev X down; sleep N; up``

Защитные механизмы (сбой никогда не должен ронять саму тестовую обвязку):

* **Netem с ограниченной областью** - qdisc ``prio`` + фильтр ``u32`` применяют
  netem только к трафику, подходящему под :class:`TrafficSelector`
  (например, dst=target:3260); остальной трафик идёт в обход сбоя.
* **Защита плоскости управления** - сбои отказываются трогать интерфейс,
  по которому идёт управляющий путь SSH/API, если область явно не ограничена.
* **Страховочный таймер (dead-man switch)** - сбои с длительностью сами
  планируют свою отмену *на узле* (``sleep N; undo``), поэтому сеть
  восстановится, даже если pytest упадёт или контроллер потеряет связь посреди теста.
* **Помеченные правила** - каждое правило iptables несёт комментарий
  ``storage-qa-fault``, поэтому :meth:`NetworkFaultInjector.clear_all` может
  вычистить остатки от ранее упавших прогонов.
"""

from __future__ import annotations

import contextlib
import logging
import re
import shlex
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

from storage_qa_framework.core.executor import CommandExecutor
from storage_qa_framework.exceptions import StorageQAError
from storage_qa_framework.utils.parsers import QdiscStats, parse_proc_net_snmp, parse_tc_qdisc

LOG = logging.getLogger(__name__)

RULE_TAG = "storage-qa-fault"
_NETEM_BAND = "1:4"
_NETEM_HANDLE = "40:"


class FaultInjectionError(StorageQAError):
    pass


@dataclass(frozen=True)
class NetemSpec:
    """Параметры ухудшения netem (нулевые значения опускаются)."""

    delay_ms: int = 0
    jitter_ms: int = 0
    delay_correlation_pct: float = 0.0
    loss_pct: float = 0.0
    loss_correlation_pct: float = 0.0
    duplicate_pct: float = 0.0
    corrupt_pct: float = 0.0
    reorder_pct: float = 0.0
    reorder_correlation_pct: float = 0.0
    rate: str | None = None          # например, "10mbit"
    limit_pkts: int | None = None

    def __post_init__(self) -> None:
        for name in ("loss_pct", "duplicate_pct", "corrupt_pct", "reorder_pct"):
            value = getattr(self, name)
            if not 0.0 <= value <= 100.0:
                raise ValueError(f"{name} must be within [0, 100], got {value}")
        if self.reorder_pct and not self.delay_ms:
            raise ValueError("netem reordering requires a non-zero delay")
        if self.jitter_ms and not self.delay_ms:
            raise ValueError("jitter requires a non-zero delay")

    def args(self) -> str:
        parts: list[str] = []
        if self.limit_pkts:
            parts.append(f"limit {self.limit_pkts}")
        if self.delay_ms:
            parts.append(f"delay {self.delay_ms}ms")
            if self.jitter_ms:
                parts.append(f"{self.jitter_ms}ms")
                if self.delay_correlation_pct:
                    parts.append(f"{self.delay_correlation_pct:g}%")
                parts.append("distribution normal")
        if self.loss_pct:
            parts.append(f"loss {self.loss_pct:g}%")
            if self.loss_correlation_pct:
                parts.append(f"{self.loss_correlation_pct:g}%")
        if self.duplicate_pct:
            parts.append(f"duplicate {self.duplicate_pct:g}%")
        if self.corrupt_pct:
            parts.append(f"corrupt {self.corrupt_pct:g}%")
        if self.reorder_pct:
            parts.append(f"reorder {self.reorder_pct:g}%")
            if self.reorder_correlation_pct:
                parts.append(f"{self.reorder_correlation_pct:g}%")
        if self.rate:
            parts.append(f"rate {self.rate}")
        if not parts:
            raise ValueError("NetemSpec has no impairment configured")
        return " ".join(parts)


@dataclass(frozen=True)
class TrafficSelector:
    """К каким исходящим пакетам применяется сбой с ограниченной областью (все поля через И)."""

    dst_ip: str | None = None
    dst_port: int | None = None
    src_port: int | None = None
    protocol: str = "tcp"

    def u32_matches(self) -> str:
        parts: list[str] = []
        if self.dst_ip:
            parts.append(f"match ip dst {self.dst_ip}/32")
        if self.protocol == "tcp":
            parts.append("match ip protocol 6 0xff")
        elif self.protocol == "udp":
            parts.append("match ip protocol 17 0xff")
        if self.dst_port:
            parts.append(f"match ip dport {self.dst_port} 0xffff")
        if self.src_port:
            parts.append(f"match ip sport {self.src_port} 0xffff")
        if not parts:
            raise ValueError("empty TrafficSelector - use an unscoped fault instead")
        return " ".join(parts)

    def iptables_matches(self, direction: str = "out") -> str:
        parts = [f"-p {self.protocol}"]
        if self.dst_ip:
            parts.append(f"{'-d' if direction == 'out' else '-s'} {self.dst_ip}")
        if self.dst_port:
            parts.append(f"{'--dport' if direction == 'out' else '--sport'} {self.dst_port}")
        if self.src_port:
            parts.append(f"{'--sport' if direction == 'out' else '--dport'} {self.src_port}")
        return " ".join(parts)


@dataclass
class ActiveFault:
    kind: str
    description: str
    undo: list[str] = field(default_factory=list)
    applied_at: float = field(default_factory=time.time)


@dataclass(frozen=True)
class TcpCounters:
    retrans_segs: int
    out_segs: int
    in_errs: int
    out_rsts: int
    timeouts: int = 0

    def __sub__(self, other: TcpCounters) -> TcpCounters:
        return TcpCounters(self.retrans_segs - other.retrans_segs, self.out_segs - other.out_segs,
                           self.in_errs - other.in_errs, self.out_rsts - other.out_rsts,
                           self.timeouts - other.timeouts)

    @property
    def retrans_ratio(self) -> float:
        return self.retrans_segs / self.out_segs if self.out_segs else 0.0


@dataclass
class TcpDelta:
    """Заполняется при выходе из контекстного менеджера ``tcp_delta``."""

    before: TcpCounters | None = None
    after: TcpCounters | None = None

    @property
    def delta(self) -> TcpCounters:
        assert self.before and self.after, "delta read before context exit"
        return self.after - self.before


class NetworkFaultInjector:
    def __init__(
        self,
        executor: CommandExecutor,
        interface: str | None = None,
        *,
        protected_ips: tuple[str, ...] = (),
    ) -> None:
        """:param interface: исходящий интерфейс; если не задан, определяется по IP цели.
        :param protected_ips: узлы плоскости управления (SSH/API), которые должны оставаться доступны.
        """
        self.ex = executor
        self._interface = interface
        self.protected_ips = protected_ips
        self.active: list[ActiveFault] = []
        self.touched_interfaces: set[str] = {interface} if interface else set()

    # -- обнаружение / защиты ----------------------------------------------------
    def interface_for(self, ip: str) -> str:
        out = self.ex.run(f"ip -o route get {shlex.quote(ip)}", timeout=10, check=True).stdout
        m = re.search(r"\bdev (\S+)", out)
        if not m:
            raise FaultInjectionError(f"cannot determine egress interface for {ip}: {out!r}")
        return m.group(1)

    def interface(self, toward: str | None = None) -> str:
        """Заданный интерфейс, иначе исходящий интерфейс в сторону *toward* (без кэша:
        узлы плоскости данных и плоскости управления живут на разных интерфейсах).
        """
        if self._interface:
            return self._interface
        if not toward:
            raise FaultInjectionError("no interface configured and no peer IP to detect it from")
        return self.interface_for(toward)

    def _control_interfaces(self) -> set[str]:
        return {self.interface_for(ip) for ip in self.protected_ips}

    def _guard_unscoped(self, iface: str) -> None:
        if iface in self._control_interfaces():
            raise FaultInjectionError(
                f"refusing unscoped fault on {iface}: it carries the control plane to "
                f"{self.protected_ips}. Pass a TrafficSelector to scope the fault.")

    def _run(self, cmd: str) -> None:
        self.ex.run(cmd, timeout=30, check=True)

    # -- L3: netem -------------------------------------------------------------------
    def apply_netem(self, spec: NetemSpec, selector: TrafficSelector | None = None,
                    interface: str | None = None) -> ActiveFault:
        iface = interface or self.interface(selector.dst_ip if selector else None)
        self.touched_interfaces.add(iface)
        if selector is None:
            self._guard_unscoped(iface)
            self._run(f"tc qdisc replace dev {iface} root netem {spec.args()}")
            desc = f"netem [{spec.args()}] on all egress of {iface}"
        else:
            # корень prio: обычный трафик -> полоса 1:2 (без изменений); отфильтрованный -> 1:4 (netem)
            self._run(f"tc qdisc replace dev {iface} root handle 1: prio bands 4 "
                      f"priomap 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1")
            self._run(f"tc qdisc replace dev {iface} parent {_NETEM_BAND} handle {_NETEM_HANDLE} "
                      f"netem {spec.args()}")
            self._run(f"tc filter add dev {iface} parent 1:0 protocol ip prio 1 u32 "
                      f"{selector.u32_matches()} flowid {_NETEM_BAND}")
            desc = f"netem [{spec.args()}] on {iface} for [{selector.u32_matches()}]"
        fault = ActiveFault("netem", desc, [f"tc qdisc del dev {iface} root 2>/dev/null || true"])
        self.active.append(fault)
        LOG.warning("FAULT APPLIED: %s", desc)
        return fault

    @contextlib.contextmanager
    def netem(self, spec: NetemSpec, selector: TrafficSelector | None = None) -> Iterator[ActiveFault]:
        fault = self.apply_netem(spec, selector)
        try:
            yield fault
        finally:
            self.remove(fault)

    def packet_loss(self, pct: float, selector: TrafficSelector | None = None,
                    correlation_pct: float = 0.0) -> contextlib.AbstractContextManager[ActiveFault]:
        return self.netem(NetemSpec(loss_pct=pct, loss_correlation_pct=correlation_pct), selector)

    def latency(self, delay_ms: int, jitter_ms: int = 0,
                selector: TrafficSelector | None = None) -> contextlib.AbstractContextManager[ActiveFault]:
        return self.netem(NetemSpec(delay_ms=delay_ms, jitter_ms=jitter_ms), selector)

    # -- L4: iptables -----------------------------------------------------------------
    def _iptables(self, chain: str, spec: str, kind: str, description: str) -> ActiveFault:
        rule = f"{chain} {spec} -m comment --comment {RULE_TAG}"
        for ip in self.protected_ips:
            if ip in spec and "--dport" not in spec and "--sport" not in spec:
                raise FaultInjectionError(f"refusing to blackhole protected control-plane peer {ip}")
        self._run(f"iptables -w 5 -I {rule}")
        fault = ActiveFault(kind, description, [f"iptables -w 5 -D {rule} 2>/dev/null || true"])
        self.active.append(fault)
        LOG.warning("FAULT APPLIED: %s", description)
        return fault

    def drop_tcp_port(self, port: int, peer_ip: str | None = None) -> ActiveFault:
        """Молча отбрасывает исходящий трафик на *port*: узел ничего не видит, TCP повторяет передачу (рост RTO)."""
        sel = TrafficSelector(dst_ip=peer_ip, dst_port=port)
        return self._iptables("OUTPUT", f"{sel.iptables_matches('out')} -j DROP", "tcp-drop",
                              f"DROP tcp egress to {peer_ip or '*'}:{port}")

    def reset_tcp_port(self, port: int, peer_ip: str | None = None) -> ActiveFault:
        """Отвечает RST на исходящие SYN/данные на *port*: быстрый явный отказ соединения."""
        sel = TrafficSelector(dst_ip=peer_ip, dst_port=port)
        return self._iptables("OUTPUT", f"{sel.iptables_matches('out')} -j REJECT --reject-with tcp-reset",
                              "tcp-reset", f"RST tcp egress to {peer_ip or '*'}:{port}")

    def partition(self, peer_ip: str, ports: tuple[int, ...] = ()) -> list[ActiveFault]:
        """Двусторонняя «чёрная дыра» между этим узлом и *peer_ip* (при необходимости по порту)."""
        if peer_ip in self.protected_ips and not ports:
            raise FaultInjectionError(f"refusing full partition from control-plane peer {peer_ip}; "
                                      f"pass data-plane ports to scope it")
        faults: list[ActiveFault] = []
        for port in ports or (None,):
            out_spec = f"-d {peer_ip}" + (f" -p tcp --dport {port}" if port else "")
            in_spec = f"-s {peer_ip}" + (f" -p tcp --sport {port}" if port else "")
            faults.append(self._iptables("OUTPUT", f"{out_spec} -j DROP", "partition",
                                         f"partition -> {peer_ip}:{port or '*'}"))
            faults.append(self._iptables("INPUT", f"{in_spec} -j DROP", "partition",
                                         f"partition <- {peer_ip}:{port or '*'}"))
        return faults

    @contextlib.contextmanager
    def partitioned(self, peer_ip: str, seconds: float, ports: tuple[int, ...] = ()) -> Iterator[list[ActiveFault]]:
        """Разделение сети на *seconds* со страховочным таймером на узле, затем восстановление."""
        faults = self.partition(peer_ip, ports)
        started = time.monotonic()
        self.schedule_heal(faults, seconds + 5)  # страховка на случай гибели контроллера
        try:
            yield faults
            remaining = seconds - (time.monotonic() - started)
            if remaining > 0:
                time.sleep(remaining)
        finally:
            for fault in faults:
                self.remove(fault)

    # -- L2: линк ---------------------------------------------------------------------
    def link_flap(self, interface: str, down_s: float) -> int:
        """Опускает *interface* на *down_s* секунд (выполняется отсоединённо на узле)."""
        self._guard_unscoped(interface)
        self.touched_interfaces.add(interface)
        cmd = f"ip link set dev {interface} down; sleep {down_s}; ip link set dev {interface} up"
        pid = self.ex.run_background(cmd, log_file=f"/tmp/link-flap-{interface}.log")
        self.active.append(ActiveFault("link-flap", f"link {interface} down {down_s}s",
                                       [f"ip link set dev {interface} up"]))
        LOG.warning("FAULT APPLIED: link %s down for %.1fs (pid %d)", interface, down_s, pid)
        return pid

    # -- жизненный цикл ---------------------------------------------------------------
    def schedule_heal(self, faults: list[ActiveFault], after_s: float) -> int:
        """Страховочный таймер: узел сам отменяет *faults* через *after_s* секунд."""
        undo = "; ".join(cmd for f in faults for cmd in f.undo)
        return self.ex.run_background(f"sleep {after_s}; {undo}", log_file="/tmp/storage-qa-heal.log")

    def remove(self, fault: ActiveFault) -> None:
        for cmd in fault.undo:
            self.ex.run(cmd, timeout=30)
        if fault in self.active:
            self.active.remove(fault)
        LOG.warning("FAULT REMOVED: %s (active %.1fs)", fault.description, time.time() - fault.applied_at)

    def clear_all(self, interfaces: tuple[str, ...] = ()) -> None:
        """Отменяет отслеживаемые сбои и вычищает помеченные остатки (от ранее упавших прогонов)."""
        for fault in list(self.active):
            self.remove(fault)
        for iface in set(interfaces) | self.touched_interfaces:
            self.ex.run(f"tc qdisc del dev {iface} root 2>/dev/null || true", timeout=15)
            self.ex.run(f"ip link set dev {iface} up 2>/dev/null || true", timeout=15)
        sweep = (f"iptables -w 5 -S | grep -- '--comment {RULE_TAG}' | sed 's/^-A /-D /' | "
                 f"while read -r rule; do eval iptables -w 5 $rule; done; true")
        self.ex.run(sweep, timeout=30)

    # -- наблюдаемость ----------------------------------------------------------------
    def tcp_counters(self) -> TcpCounters:
        tcp = parse_proc_net_snmp(self.ex.run("cat /proc/net/snmp", timeout=10, check=True).stdout)
        ext = parse_proc_net_snmp(self.ex.run("cat /proc/net/netstat", timeout=10).stdout, "TcpExt")
        return TcpCounters(tcp.get("RetransSegs", 0), tcp.get("OutSegs", 0), tcp.get("InErrs", 0),
                           tcp.get("OutRsts", 0), ext.get("TCPTimeouts", 0))

    @contextlib.contextmanager
    def tcp_delta(self) -> Iterator[TcpDelta]:
        holder = TcpDelta(before=self.tcp_counters())
        try:
            yield holder
        finally:
            holder.after = self.tcp_counters()
            LOG.info("TCP delta on %s: %s", self.ex.host, holder.delta)

    def qdisc_stats(self, interface: str) -> list[QdiscStats]:
        iface = interface
        return parse_tc_qdisc(self.ex.run(f"tc -s qdisc show dev {iface}", timeout=10).stdout)

    def snapshot(self) -> str:
        """Читаемое состояние сети для диагностики падений."""
        filters = [f"tc filter show dev {i}" for i in sorted(self.touched_interfaces)]
        cmds = ["ip -br addr", "ip route", "ip -s link", "tc -s qdisc show", *filters,
                "iptables -w 5 -L -n -v --line-numbers",
                "ss -tanpi",
                "nstat -az TcpRetransSegs TcpExtTCPTimeouts TcpOutRsts TcpExtTCPLostRetransmit 2>/dev/null"]
        return "\n\n".join(f"$ {c}\n{self.ex.run(c, timeout=20).stdout}" for c in cmds)


class PacketCapture:
    """Кольцевой захват tcpdump на узле; pcap прикладывается к упавшим тестам."""

    def __init__(self, executor: CommandExecutor, interface: str, bpf: str, snaplen: int = 128) -> None:
        self.ex = executor
        self.interface = interface
        self.bpf = bpf
        self.snaplen = snaplen
        self.path = f"/tmp/storage-qa-{int(time.time() * 1000)}.pcap"
        self.pid: int | None = None

    def start(self) -> PacketCapture:
        cmd = (f"tcpdump -i {self.interface} -nn -s {self.snaplen} -U -w {self.path} "
               f"-C 50 -W 2 {shlex.quote(self.bpf)}")
        self.pid = self.ex.run_background(cmd, log_file=f"{self.path}.log")
        time.sleep(0.5)  # даём tcpdump подключиться до начала трафика
        return self

    def stop(self) -> None:
        if self.pid:
            self.ex.kill(self.pid, "INT")
            self.ex.wait_pid(self.pid, timeout=10)
            self.pid = None

    def files(self) -> list[str]:
        return self.ex.run(f"ls {self.path}* 2>/dev/null | grep -v '\\.log$'", timeout=10).lines()

    def count(self, bpf: str = "") -> int:
        total = 0
        for f in self.files():
            out = self.ex.run(f"tcpdump -nn -r {f} {shlex.quote(bpf) if bpf else ''} 2>/dev/null | wc -l",
                              timeout=60).stdout.strip()
            total += int(out or 0)
        return total

    def rst_count(self) -> int:
        return self.count("tcp[tcpflags] & tcp-rst != 0")

    def cleanup(self) -> None:
        self.stop()
        self.ex.run(f"rm -f {self.path}*", timeout=10)
