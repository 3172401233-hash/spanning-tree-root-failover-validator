"""In-memory multi-bridge network simulator.

The simulator owns the links, delivers BPDUs between bridges once per
time slice (optionally with per-link delay to model late BPDUs), and
records evidence: forwarding loops, dual-root intervals and snapshots.
No real network I/O is performed anywhere in this module.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, List, Optional, Tuple

from .bridge import STPBridge
from .model import BPDU, PortState


@dataclass
class Link:
    a: str
    port_a: str
    b: str
    port_b: str
    up: bool = True
    delay: int = 0  # extra time slices a BPDU spends in flight

    def other(self, mac: str) -> Tuple[str, str]:
        return (self.b, self.port_b) if mac == self.a else (self.a, self.port_a)


class Network:
    def __init__(self, max_age: int = 6, forward_delay: int = 3, hello_time: int = 2):
        self._params = dict(max_age=max_age, forward_delay=forward_delay, hello_time=hello_time)
        self.bridges: Dict[str, STPBridge] = {}
        self.links: List[Link] = []
        self.tick_count: int = 0
        self.events: List[dict] = []
        self.loop_evidence: List[dict] = []
        self.dual_root_intervals: List[dict] = []
        self.snapshots: List[dict] = []
        self._in_flight: List[Tuple[int, str, str, BPDU]] = []
        self._open_dual_root: Optional[dict] = None

    # ------------------------------------------------------------------
    # Topology construction / events
    # ------------------------------------------------------------------
    def add_bridge(self, priority: int, mac: str, ports: Dict[str, int]) -> STPBridge:
        bridge = STPBridge(priority, mac, ports, **self._params)
        self.bridges[mac] = bridge
        return bridge

    def add_link(self, a: str, port_a: str, b: str, port_b: str, delay: int = 0) -> Link:
        link = Link(a, port_a, b, port_b, delay=delay)
        self.links.append(link)
        return link

    def _find_link(self, mac: str, port: str) -> Optional[Link]:
        for link in self.links:
            if (link.a, link.port_a) == (mac, port) or (link.b, link.port_b) == (mac, port):
                return link
        return None

    def fail_link(self, mac: str, port: str) -> None:
        link = self._find_link(mac, port)
        assert link is not None, "no such link"
        link.up = False
        self.bridges[link.a].link_down(link.port_a)
        self.bridges[link.b].link_down(link.port_b)
        self.events.append({"tick": self.tick_count, "event": "link-down",
                            "link": [link.a, link.port_a, link.b, link.port_b]})

    def restore_link(self, mac: str, port: str) -> None:
        link = self._find_link(mac, port)
        assert link is not None, "no such link"
        link.up = True
        self.bridges[link.a].link_up(link.port_a)
        self.bridges[link.b].link_up(link.port_b)
        self.events.append({"tick": self.tick_count, "event": "link-up",
                            "link": [link.a, link.port_a, link.b, link.port_b]})

    def restart_bridge(self, mac: str) -> None:
        self.bridges[mac].restart()
        self.events.append({"tick": self.tick_count, "event": "process-restart", "bridge": mac})

    def inject_bpdu(self, mac: str, port: str, bpdu: BPDU) -> str:
        """Deliver a BPDU out of band (used to replay stale BPDUs)."""
        result = self.bridges[mac].receive_bpdu(port, bpdu)
        self.events.append({"tick": self.tick_count, "event": "inject-bpdu",
                            "bridge": mac, "port": port, "result": result})
        return result

    # ------------------------------------------------------------------
    # Time-sliced run loop
    # ------------------------------------------------------------------
    def run(self, ticks: int) -> None:
        for _ in range(ticks):
            self.step()

    def step(self) -> None:
        self.tick_count += 1
        for bridge in self.bridges.values():
            bridge.tick()
        for bridge in self.bridges.values():
            for port_name, bpdu in bridge.emit():
                link = self._find_link(bridge.id.mac, port_name)
                if link is None or not link.up:
                    continue
                peer_mac, peer_port = link.other(bridge.id.mac)
                deliver_at = self.tick_count + link.delay
                self._in_flight.append((deliver_at, peer_mac, peer_port, bpdu))
        due, self._in_flight = (
            [item for item in self._in_flight if item[0] <= self.tick_count],
            [item for item in self._in_flight if item[0] > self.tick_count],
        )
        for _, mac, port, bpdu in due:
            aged = replace(bpdu, message_age=bpdu.message_age + 1)
            self.bridges[mac].receive_bpdu(port, aged)
        self._detect_loop()
        self._track_dual_root()
        self._snapshot()

    # ------------------------------------------------------------------
    # Evidence collection
    # ------------------------------------------------------------------
    def _forwarding_adjacency(self) -> Dict[str, List[str]]:
        adj: Dict[str, List[str]] = {mac: [] for mac in self.bridges}
        for link in self.links:
            if not link.up:
                continue
            pa = self.bridges[link.a].ports[link.port_a]
            pb = self.bridges[link.b].ports[link.port_b]
            if pa.state == PortState.FORWARDING and pb.state == PortState.FORWARDING:
                adj[link.a].append(link.b)
                adj[link.b].append(link.a)
        return adj

    def _detect_loop(self) -> None:
        adj = self._forwarding_adjacency()
        visited: Dict[str, Optional[str]] = {}

        def dfs(node: str, parent: Optional[str], path: List[str]) -> Optional[List[str]]:
            visited[node] = parent
            for nxt in adj[node]:
                if nxt == parent:
                    continue
                if nxt in visited:
                    if nxt in path:
                        return path[path.index(nxt):] + [nxt]
                    continue
                cycle = dfs(nxt, node, path + [nxt])
                if cycle:
                    return cycle
            return None

        for mac in adj:
            if mac not in visited:
                cycle = dfs(mac, None, [mac])
                if cycle:
                    if not self.loop_evidence or self.loop_evidence[-1]["cycle"] != cycle:
                        self.loop_evidence.append({"tick": self.tick_count, "cycle": cycle})
                    return

    def _track_dual_root(self) -> None:
        roots = {bridge.root for bridge in self.bridges.values()}
        if len(roots) > 1:
            if self._open_dual_root is None:
                self._open_dual_root = {"start": self.tick_count,
                                        "roots": sorted(str(r) for r in roots)}
        elif self._open_dual_root is not None:
            self._open_dual_root["end"] = self.tick_count - 1
            self.dual_root_intervals.append(self._open_dual_root)
            self._open_dual_root = None

    def _snapshot(self) -> None:
        self.snapshots.append({
            "tick": self.tick_count,
            "bridges": {mac: b.snapshot() for mac, b in sorted(self.bridges.items())},
            "forwarding": {mac: b.forwarding_ports() for mac, b in sorted(self.bridges.items())},
        })

    # ------------------------------------------------------------------
    # Results
    # ------------------------------------------------------------------
    def converged(self) -> bool:
        roots = {bridge.root for bridge in self.bridges.values()}
        return len(roots) == 1

    def record(self) -> dict:
        """Full persistent record consumed by the convergence planner."""
        intervals = list(self.dual_root_intervals)
        if self._open_dual_root is not None:
            open_interval = dict(self._open_dual_root)
            open_interval["end"] = self.tick_count
            intervals.append(open_interval)
        return {
            "params": dict(self._params),
            "bridges": {
                mac: {"priority": b.id.priority, "root": str(b.root),
                      "root_cost": b.root_cost, "root_port": b.root_port,
                      "stale_bpdus": [
                          {"port": s.port, "reason": s.reason,
                           "bpdu_root": str(s.bpdu.root), "bpdu_seq": s.bpdu.seq}
                          for s in b.stale_bpdus
                      ]}
                for mac, b in sorted(self.bridges.items())
            },
            "links": [
                {"a": l.a, "port_a": l.port_a, "b": l.b, "port_b": l.port_b, "up": l.up}
                for l in self.links
            ],
            "events": self.events,
            "loop_evidence": self.loop_evidence,
            "dual_root_intervals": intervals,
            "snapshots": self.snapshots,
        }
