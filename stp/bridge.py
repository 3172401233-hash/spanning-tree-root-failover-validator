"""Per-bridge STP state machine, evaluated in discrete time slices.

Each call to :meth:`STPBridge.tick` advances one time slice: BPDU
information ages, expired information is dropped, port roles are
recomputed and the listening/learning/forwarding machine advances.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .model import BPDU, INF_PORT_ID, BridgeID, PortRole, PortState

#: States a port passes through on its way to FORWARDING.
_FORWARD_NEXT = {
    PortState.BLOCKING: PortState.LISTENING,
    PortState.LISTENING: PortState.LEARNING,
    PortState.LEARNING: PortState.FORWARDING,
}


@dataclass
class Port:
    name: str
    number: int
    cost: int
    priority: int = 128
    link_up: bool = True
    state: PortState = PortState.BLOCKING
    role: PortRole = PortRole.BLOCKED
    info: Optional[BPDU] = None
    info_age: int = 0
    state_ticks: int = 0
    # Highest (epoch, seq) accepted on this port; survives link flaps so
    # that a BPDU replayed after a flap is still recognised as stale.
    last_seen: Tuple[int, int] = (-1, -1)

    @property
    def port_id(self) -> Tuple[int, int]:
        return (self.priority, self.number)


@dataclass
class StaleBPDU:
    """Evidence for a discarded stale / late BPDU."""

    port: str
    reason: str
    bpdu: BPDU


class STPBridge:
    def __init__(
        self,
        priority: int,
        mac: str,
        ports: Dict[str, int],
        max_age: int = 6,
        forward_delay: int = 3,
        hello_time: int = 2,
    ) -> None:
        self.id = BridgeID(priority, mac)
        self.max_age = max_age
        self.forward_delay = forward_delay
        self.hello_time = hello_time
        self.ports: Dict[str, Port] = {
            name: Port(name=name, number=index + 1, cost=cost)
            for index, (name, cost) in enumerate(sorted(ports.items()))
        }
        self.root: BridgeID = self.id
        self.root_cost: int = 0
        self.root_port: Optional[str] = None
        self.epoch: int = 0
        self._seq: int = 0
        self._hello_ticks: int = 0
        self._tc_while: int = 0
        self._tcn_pending: bool = False
        self.stale_bpdus: List[StaleBPDU] = []
        self.restart_count: int = 0
        self._recompute()

    # ------------------------------------------------------------------
    # Event inputs
    # ------------------------------------------------------------------
    def receive_bpdu(self, port_name: str, bpdu: BPDU) -> str:
        """Process one received BPDU. Returns a short event tag."""
        port = self.ports[port_name]
        if not port.link_up:
            return "rx-on-down-port"
        if bpdu.tcn:
            # Topology change notification: acknowledge by setting the TC
            # flag on our own BPDUs for a while and propagate upstream.
            self._tc_while = self.max_age + self.forward_delay
            if self.root_port is not None:
                self._tcn_pending = True
            return "tcn"
        if bpdu.message_age >= self.max_age:
            self.stale_bpdus.append(StaleBPDU(port_name, "expired-message-age", bpdu))
            return "stale-expired"
        seen = (bpdu.epoch, bpdu.seq)
        if seen <= port.last_seen:
            # Late / replayed BPDU: never let it move the state machine.
            self.stale_bpdus.append(StaleBPDU(port_name, "stale-sequence", bpdu))
            return "stale-sequence"
        port.last_seen = seen
        port.info = bpdu
        port.info_age = bpdu.message_age
        self._recompute()
        return "accepted"

    def link_down(self, port_name: str) -> None:
        port = self.ports[port_name]
        port.link_up = False
        port.state = PortState.DISABLED
        port.role = PortRole.DISABLED
        port.info = None
        port.state_ticks = 0
        self._note_topology_change()
        self._recompute()

    def link_up(self, port_name: str) -> None:
        port = self.ports[port_name]
        port.link_up = True
        port.state = PortState.BLOCKING
        port.info = None
        port.state_ticks = 0
        self._note_topology_change()
        self._recompute()

    def restart(self) -> None:
        """Process restart: all learned BPDU information is lost."""
        self.restart_count += 1
        self.epoch += 1
        self._seq = 0
        self._hello_ticks = 0
        self._tc_while = 0
        self._tcn_pending = False
        for port in self.ports.values():
            port.info = None
            port.info_age = 0
            port.state_ticks = 0
            if port.link_up:
                port.state = PortState.BLOCKING
        self._note_topology_change()
        self._recompute()

    # ------------------------------------------------------------------
    # Time-slice evaluation
    # ------------------------------------------------------------------
    def tick(self) -> None:
        for port in self.ports.values():
            if port.info is not None:
                port.info_age += 1
                if port.info_age > self.max_age:
                    # Root (or a relay on the path) went silent: age out.
                    port.info = None
        self._recompute()
        for port in self.ports.values():
            self._advance_port(port)
        self._hello_ticks += 1
        if self._tc_while > 0:
            self._tc_while -= 1

    def emit(self) -> List[Tuple[str, BPDU]]:
        """BPDUs to send on this time slice (config + pending TCN)."""
        out: List[Tuple[str, BPDU]] = []
        if self._tcn_pending and self.root_port is not None:
            self._tcn_pending = False
            out.append((self.root_port, self._make_bpdu(self.ports[self.root_port], tcn=True)))
        if self._hello_ticks >= self.hello_time:
            self._hello_ticks = 0
            for port in self.ports.values():
                if port.link_up and port.role == PortRole.DESIGNATED:
                    out.append((port.name, self._make_bpdu(port)))
        return out

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _make_bpdu(self, port: Port, tcn: bool = False) -> BPDU:
        self._seq += 1
        # Like 802.1D, a non-root bridge *relays* the root's BPDU: the
        # message age of the info on its root port is carried along (and
        # incremented per hop on delivery), so information about a dead
        # root grows stale instead of looping forever.
        message_age = 0
        if self.root_port is not None:
            info = self.ports[self.root_port].info
            if info is not None:
                message_age = info.message_age
        return BPDU(
            root=self.root,
            root_cost=self.root_cost,
            sender=self.id,
            port_id=port.port_id,
            seq=self._seq,
            epoch=self.epoch,
            message_age=message_age,
            topology_change=self._tc_while > 0,
            tcn=tcn,
        )

    def _recompute(self) -> None:
        best = (self.id, 0, self.id, INF_PORT_ID, INF_PORT_ID)
        root_port: Optional[str] = None
        for port in self.ports.values():
            if not port.link_up or port.info is None:
                continue
            vec = (
                port.info.root,
                port.info.root_cost + port.cost,
                port.info.sender,
                port.info.port_id,
                port.port_id,
            )
            if vec < best:
                best = vec
                root_port = port.name
        changed = (best[0], root_port) != (self.root, self.root_port)
        self.root, self.root_cost, self.root_port = best[0], best[1], root_port
        for port in self.ports.values():
            if not port.link_up:
                port.role = PortRole.DISABLED
            elif port.name == root_port:
                port.role = PortRole.ROOT
            elif port.info is None:
                port.role = PortRole.DESIGNATED
            else:
                mine = (self.root, self.root_cost, self.id, port.port_id)
                theirs = port.info.vector()
                port.role = PortRole.DESIGNATED if mine < theirs else PortRole.BLOCKED
        if changed:
            self._note_topology_change()

    def _advance_port(self, port: Port) -> None:
        if not port.link_up:
            port.state = PortState.DISABLED
            port.state_ticks = 0
            return
        wants_forwarding = port.role in (PortRole.ROOT, PortRole.DESIGNATED)
        if not wants_forwarding:
            if port.state != PortState.BLOCKING:
                # Blocking is always safe: transition immediately.
                port.state = PortState.BLOCKING
                port.state_ticks = 0
                self._note_topology_change()
            return
        if port.state == PortState.FORWARDING:
            return
        if port.state == PortState.BLOCKING:
            port.state = PortState.LISTENING
            port.state_ticks = 0
            return
        port.state_ticks += 1
        if port.state_ticks >= self.forward_delay:
            port.state = _FORWARD_NEXT[port.state]
            port.state_ticks = 0
            if port.state == PortState.FORWARDING:
                self._note_topology_change()

    def _note_topology_change(self) -> None:
        if self.root_port is not None:
            self._tcn_pending = True

    # ------------------------------------------------------------------
    # Views
    # ------------------------------------------------------------------
    def forwarding_ports(self) -> List[str]:
        return sorted(
            p.name for p in self.ports.values() if p.state == PortState.FORWARDING
        )

    def snapshot(self) -> dict:
        return {
            "root": str(self.root),
            "root_cost": self.root_cost,
            "root_port": self.root_port,
            "ports": {
                name: {"role": p.role.value, "state": p.state.value}
                for name, p in sorted(self.ports.items())
            },
        }
