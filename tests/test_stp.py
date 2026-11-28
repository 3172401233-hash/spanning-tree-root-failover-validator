"""Tests for the STP state machine and convergence planner."""

from __future__ import annotations

import os
import tempfile
import unittest

from stp.model import BPDU, BridgeID, PortRole, PortState
from stp.network import Network
from stp.persistence import load_run, save_run
from stp.planner import ConvergencePlanner

A = "00:00:00:00:00:0a"
B = "00:00:00:00:00:0b"
C = "00:00:00:00:00:0c"
D = "00:00:00:00:00:0d"


def build_mesh(bc_delay=0, cd_delay=0):
    """A(4096) -- B(8192) -- C(8192) -- D(16384), with B-C and C-D links."""
    net = Network(max_age=6, forward_delay=3, hello_time=2)
    net.add_bridge(4096, A, {"p1": 10, "p2": 10})
    net.add_bridge(8192, B, {"p1": 10, "p2": 10, "p3": 10})
    net.add_bridge(8192, C, {"p1": 10, "p2": 10, "p3": 10})
    net.add_bridge(16384, D, {"p1": 10, "p2": 10})
    net.add_link(A, "p1", B, "p1")
    net.add_link(A, "p2", C, "p1")
    net.add_link(B, "p2", C, "p2", delay=bc_delay)
    net.add_link(B, "p3", D, "p1")
    net.add_link(C, "p3", D, "p2", delay=cd_delay)
    return net


def forwarding_cycle(net):
    """Return a cycle in the current forwarding graph, or None."""
    adj = {mac: [] for mac in net.bridges}
    for link in net.links:
        if not link.up:
            continue
        sa = net.bridges[link.a].ports[link.port_a].state
        sb = net.bridges[link.b].ports[link.port_b].state
        if sa == PortState.FORWARDING and sb == PortState.FORWARDING:
            adj[link.a].append(link.b)
            adj[link.b].append(link.a)
    visited = set()

    def dfs(node, parent, path):
        visited.add(node)
        for nxt in adj[node]:
            if nxt == parent:
                continue
            if nxt in path:
                return path
            if nxt not in visited:
                found = dfs(nxt, node, path + [nxt])
                if found:
                    return found
        return None

    for mac in adj:
        if mac not in visited:
            found = dfs(mac, None, [mac])
            if found:
                return found
    return None


class ConvergenceTests(unittest.TestCase):
    def test_initial_convergence_single_root(self):
        net = build_mesh()
        net.run(30)
        self.assertTrue(net.converged())
        for bridge in net.bridges.values():
            self.assertEqual(bridge.root, BridgeID(4096, A))
        # Every non-root bridge has exactly one root port.
        for mac in (B, C, D):
            roles = [p.role for p in net.bridges[mac].ports.values()]
            self.assertEqual(roles.count(PortRole.ROOT), 1)
        self.assertIsNone(forwarding_cycle(net))

    def test_bridge_id_tie_break(self):
        # B and C share priority 8192: the lower MAC (B) must win once A
        # is gone, and the root choice must be deterministic.
        net = build_mesh()
        net.run(30)
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(60)
        for mac in (B, C, D):
            self.assertEqual(net.bridges[mac].root, BridgeID(8192, B))
        # Root-port tie break: D has equal-cost paths via B and C; the
        # port towards the lower-sender-id bridge (B) must win.
        self.assertEqual(net.bridges[D].root_port, "p1")

    def test_root_bridge_failure_failover(self):
        net = build_mesh()
        net.run(30)
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(60)
        # A is partitioned and keeps claiming itself; B/C/D must agree on B.
        for mac in (B, C, D):
            self.assertEqual(net.bridges[mac].root, BridgeID(8192, B))
        self.assertEqual(net.bridges[B].root_port, None)
        self.assertIsNone(forwarding_cycle(net))
        # A dual-root interval must have been recorded while B took over.
        self.assertTrue(net.record()["dual_root_intervals"])

    def test_stale_bpdu_rejected(self):
        net = build_mesh()
        net.run(30)
        bridge = net.bridges[B]
        last = bridge.ports["p1"].last_seen
        self.assertGreater(last[1], 0)
        # Replay an old BPDU from A claiming to be root with an old seq.
        stale = BPDU(root=BridgeID(4096, A), root_cost=0,
                     sender=BridgeID(4096, A), port_id=(128, 1),
                     seq=last[1] - 1, epoch=last[0])
        result = net.inject_bpdu(B, "p1", stale)
        self.assertEqual(result, "stale-sequence")
        self.assertEqual(bridge.root, BridgeID(4096, A))  # unchanged belief
        self.assertEqual(len(bridge.stale_bpdus), 1)
        self.assertEqual(bridge.stale_bpdus[0].reason, "stale-sequence")

    def test_expired_bpdu_rejected(self):
        net = build_mesh()
        net.run(30)
        bridge = net.bridges[B]
        ancient = BPDU(root=BridgeID(0, "00:00:00:00:00:00"), root_cost=0,
                       sender=BridgeID(0, "00:00:00:00:00:00"),
                       port_id=(128, 1), seq=10 ** 6, epoch=99,
                       message_age=net.bridges[B].max_age)
        result = net.inject_bpdu(B, "p1", ancient)
        self.assertEqual(result, "stale-expired")
        self.assertEqual(bridge.root, BridgeID(4096, A))

    def test_late_bpdu_does_not_revert_root_after_failover(self):
        net = build_mesh()
        net.run(30)
        # Capture a genuine pre-failure BPDU from A (as stored by B).
        pre_failure = net.bridges[B].ports["p1"].info
        self.assertIsNotNone(pre_failure)
        self.assertEqual(pre_failure.sender, BridgeID(4096, A))
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(60)
        self.assertEqual(net.bridges[C].root, BridgeID(8192, B))
        # The topology heals and A wins again with fresh sequence numbers.
        net.restore_link(A, "p1")
        net.restore_link(A, "p2")
        net.run(60)
        self.assertEqual(net.bridges[C].root, BridgeID(4096, A))
        # The old pre-failure BPDU finally arrives late: must be dropped
        # as stale and must not move the state machine.
        result = net.inject_bpdu(C, "p1", pre_failure)
        self.assertIn(result, ("stale-sequence", "stale-expired"))
        self.assertEqual(net.bridges[C].root, BridgeID(4096, A))
        self.assertTrue(net.bridges[C].stale_bpdus)

    def test_process_restart(self):
        net = build_mesh()
        net.run(30)
        net.restart_bridge(B)
        bridge = net.bridges[B]
        self.assertEqual(bridge.restart_count, 1)
        self.assertEqual(bridge.root, bridge.id)  # amnesiac: claims itself
        net.run(30)
        self.assertTrue(net.converged())
        self.assertEqual(bridge.root, BridgeID(4096, A))
        # Post-restart BPDUs (epoch bumped) are accepted by neighbours.
        self.assertEqual(net.bridges[A].ports["p1"].last_seen[0], 1)

    def test_transient_loop_detected_and_resolved(self):
        net = build_mesh(bc_delay=2, cd_delay=2)
        net.run(30)
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(60)
        evidence = net.record()["loop_evidence"]
        self.assertTrue(evidence, "expected a transient loop during failover")
        self.assertIn("tick", evidence[0])
        self.assertGreaterEqual(len(evidence[0]["cycle"]), 3)
        # The loop is transient: the final forwarding state is loop-free.
        self.assertIsNone(forwarding_cycle(net))

    def test_multiple_topology_changes(self):
        net = build_mesh(bc_delay=2, cd_delay=2)
        net.run(30)
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(40)
        net.restore_link(A, "p1")
        net.run(30)
        net.fail_link(B, "p3")
        net.run(30)
        net.restore_link(A, "p2")
        net.restore_link(B, "p3")
        net.restart_bridge(D)
        net.run(60)
        self.assertTrue(net.converged())
        for bridge in net.bridges.values():
            self.assertEqual(bridge.root, BridgeID(4096, A))
        self.assertIsNone(forwarding_cycle(net))
        record = net.record()
        # Several change events were logged and dual-root phases recorded.
        self.assertGreaterEqual(len(record["events"]), 6)
        self.assertTrue(record["dual_root_intervals"])


class PlannerTests(unittest.TestCase):
    def _run_scenario(self):
        net = build_mesh(bc_delay=2, cd_delay=2)
        net.run(30)
        net.fail_link(A, "p1")
        net.fail_link(A, "p2")
        net.run(40)
        net.restore_link(A, "p1")
        net.restore_link(A, "p2")
        net.run(60)
        return net

    def test_recovery_plan_shape_and_safety(self):
        net = self._run_scenario()
        planner = ConvergencePlanner(net.record())
        plan = planner.recovery_plan()
        self.assertTrue(plan)
        # Blocking actions always precede any forwarding enablement.
        stages = [a["stage"] for a in plan]
        self.assertEqual(stages[0], "block-redundant")
        first_enable = stages.index("enable-root-port")
        self.assertTrue(all(s == "block-redundant" for s in stages[:first_enable]))
        # Steps are numbered sequentially and the plan is loop-safe.
        self.assertEqual([a["step"] for a in plan], list(range(1, len(plan) + 1)))
        self.assertEqual(planner.verify_plan(plan), [])

    def test_forwarding_ports_and_evidence_outputs(self):
        net = self._run_scenario()
        planner = ConvergencePlanner(net.record())
        forwarding = planner.forwarding_ports()
        self.assertEqual(set(forwarding), {A, B, C, D})
        self.assertEqual(forwarding, net.snapshots[-1]["forwarding"])
        self.assertTrue(planner.loop_evidence())
        self.assertTrue(planner.dual_root_intervals())

    def test_persistence_roundtrip(self):
        net = self._run_scenario()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "snapshot.json")
            save_run(net.record(), path)
            planner = ConvergencePlanner.from_file(path)
            self.assertEqual(planner.forwarding_ports(),
                             net.snapshots[-1]["forwarding"])
            self.assertEqual(planner.verify_plan(), [])
            loaded = load_run(path)
            self.assertEqual(len(loaded["links"]), 5)


if __name__ == "__main__":
    unittest.main()
