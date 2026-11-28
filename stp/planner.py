"""Convergence planner.

Reads a persisted run record (topology snapshots plus evidence) and
produces a *safe* convergence plan: an ordered list of actions that
moves every port from a cold, all-blocking start to the converged
forwarding state without ever creating a loop. Blocking actions always
come first; root ports are enabled closest-to-root first; designated
ports come last, ordered by their bridge's cost to the root.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from .persistence import load_run


class ConvergencePlanner:
    def __init__(self, record: dict) -> None:
        self.record = record
        self.snapshots: List[dict] = record.get("snapshots", [])
        self.links: List[dict] = record.get("links", [])

    @classmethod
    def from_file(cls, path: str) -> "ConvergencePlanner":
        return cls(load_run(path))

    # ------------------------------------------------------------------
    # Outputs: forwarding ports and evidence
    # ------------------------------------------------------------------
    def forwarding_ports(self, tick: Optional[int] = None) -> Dict[str, List[str]]:
        snap = self._snapshot_at(tick)
        return snap["forwarding"]

    def loop_evidence(self) -> List[dict]:
        return list(self.record.get("loop_evidence", []))

    def dual_root_intervals(self) -> List[dict]:
        return list(self.record.get("dual_root_intervals", []))

    def _snapshot_at(self, tick: Optional[int]) -> dict:
        if not self.snapshots:
            raise ValueError("record contains no snapshots")
        if tick is None:
            return self.snapshots[-1]
        for snap in self.snapshots:
            if snap["tick"] == tick:
                return snap
        raise ValueError("no snapshot at tick %r" % (tick,))

    # ------------------------------------------------------------------
    # Recovery plan
    # ------------------------------------------------------------------
    def recovery_plan(self) -> List[dict]:
        """Ordered, loop-safe convergence actions for the final topology."""
        final = self._snapshot_at(None)
        bridges = final["bridges"]
        order_keys = self._distance_order(bridges)
        plan: List[dict] = []
        step = 0

        # Stage 0: make sure every redundant port is blocked first.
        for mac in order_keys:
            for port, info in sorted(bridges[mac]["ports"].items()):
                if info["role"] == "blocked":
                    step += 1
                    plan.append({
                        "step": step, "stage": "block-redundant",
                        "bridge": mac, "port": port, "action": "block",
                        "reason": "redundant path; block before any forwarding change",
                    })

        # Stage 1: root ports, closest to the root first.
        for mac in order_keys:
            root_port = bridges[mac]["root_port"]
            if root_port is not None:
                step += 1
                plan.append({
                    "step": step, "stage": "enable-root-port",
                    "bridge": mac, "port": root_port,
                    "action": "listening->learning->forwarding",
                    "reason": "root port (cost %s to root %s)"
                              % (bridges[mac]["root_cost"], bridges[mac]["root"]),
                })

        # Stage 2: designated ports, again closest to the root first.
        for mac in order_keys:
            for port, info in sorted(bridges[mac]["ports"].items()):
                if info["role"] == "designated":
                    step += 1
                    plan.append({
                        "step": step, "stage": "enable-designated-port",
                        "bridge": mac, "port": port,
                        "action": "listening->learning->forwarding",
                        "reason": "designated port on segment",
                    })
        return plan

    def verify_plan(self, plan: Optional[List[dict]] = None) -> List[str]:
        """Check that no prefix of the plan creates a forwarding loop.

        Returns a list of human-readable violations (empty when safe).
        """
        if plan is None:
            plan = self.recovery_plan()
        violations: List[str] = []
        forwarding: set = set()
        for action in plan:
            key = (action["bridge"], action["port"])
            if action["action"] == "block":
                forwarding.discard(key)
            else:
                forwarding.add(key)
            cycle = self._find_cycle(forwarding)
            if cycle is not None:
                violations.append(
                    "step %s (%s:%s) creates loop %s"
                    % (action["step"], action["bridge"], action["port"], "->".join(cycle))
                )
        return violations

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _distance_order(self, bridges: Dict[str, dict]) -> List[str]:
        """Bridge MACs ordered by (root_cost, bridge id): root first."""
        def key(mac: str) -> Tuple[int, int, str]:
            info = bridges[mac]
            priority = self.record.get("bridges", {}).get(mac, {}).get("priority", 32768)
            return (info["root_cost"], priority, mac)
        return sorted(bridges, key=key)

    def _find_cycle(self, forwarding: set) -> Optional[List[str]]:
        adj: Dict[str, List[str]] = {}
        for link in self.links:
            if not link.get("up", True):
                continue
            a_end = (link["a"], link["port_a"])
            b_end = (link["b"], link["port_b"])
            if a_end in forwarding and b_end in forwarding:
                adj.setdefault(link["a"], []).append(link["b"])
                adj.setdefault(link["b"], []).append(link["a"])
        visited: set = set()

        def dfs(node: str, parent: Optional[str], path: List[str]) -> Optional[List[str]]:
            visited.add(node)
            for nxt in adj.get(node, []):
                if nxt == parent:
                    continue
                if nxt in path:
                    return path[path.index(nxt):] + [nxt]
                if nxt not in visited:
                    cycle = dfs(nxt, node, path + [nxt])
                    if cycle:
                        return cycle
            return None

        for mac in adj:
            if mac not in visited:
                cycle = dfs(mac, None, [mac])
                if cycle:
                    return cycle
        return None
