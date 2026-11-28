"""Demo: root-bridge failure, failover, and safe recovery planning.

Run with:  python -m stp [snapshot.json]
Everything is simulated in memory; no real BPDU is ever sent.
"""

from __future__ import annotations

import sys

from .network import Network
from .persistence import save_run
from .planner import ConvergencePlanner

A = "00:00:00:00:00:0a"
B = "00:00:00:00:00:0b"
C = "00:00:00:00:00:0c"
D = "00:00:00:00:00:0d"


def build() -> Network:
    net = Network(max_age=6, forward_delay=3, hello_time=2)
    net.add_bridge(4096, A, {"p1": 10, "p2": 10})
    net.add_bridge(8192, B, {"p1": 10, "p2": 10, "p3": 10})
    net.add_bridge(8192, C, {"p1": 10, "p2": 10, "p3": 10})
    net.add_bridge(16384, D, {"p1": 10, "p2": 10})
    net.add_link(A, "p1", B, "p1")
    net.add_link(A, "p2", C, "p1")
    net.add_link(B, "p2", C, "p2", delay=2)  # delayed segments model slow
    net.add_link(C, "p3", D, "p2", delay=2)  # BPDU propagation
    net.add_link(B, "p3", D, "p1")
    return net


def main() -> None:
    out_path = sys.argv[1] if len(sys.argv) > 1 else "stp_snapshot.json"
    net = build()

    net.run(30)
    print("phase 1 converged, root =", {mac: str(b.root) for mac, b in net.bridges.items()})

    # Root bridge A loses both links: B/C/D must re-elect among themselves.
    net.fail_link(A, "p1")
    net.fail_link(A, "p2")
    net.run(40)
    print("phase 2 (root failed), roots =", {mac: str(b.root) for mac, b in net.bridges.items()})

    # Heal the topology: A comes back and must win again.
    net.restore_link(A, "p1")
    net.restore_link(A, "p2")
    net.run(40)
    print("phase 3 (root healed), roots =", {mac: str(b.root) for mac, b in net.bridges.items()})

    save_run(net.record(), out_path)
    planner = ConvergencePlanner.from_file(out_path)

    print("\nforwarding ports (final):")
    for mac, ports in planner.forwarding_ports().items():
        print("  %s: %s" % (mac, ", ".join(ports) or "-"))

    print("\nloop evidence:")
    for ev in planner.loop_evidence():
        print("  tick %d: cycle %s" % (ev["tick"], " -> ".join(ev["cycle"])))
    if not planner.loop_evidence():
        print("  (none)")

    print("\ndual-root intervals:")
    for iv in planner.dual_root_intervals():
        print("  ticks %s-%s: %s" % (iv["start"], iv["end"], ", ".join(iv["roots"])))

    print("\nrecovery order:")
    for action in planner.recovery_plan():
        print("  %2d. [%s] %s %s -> %s (%s)"
              % (action["step"], action["stage"], action["bridge"],
                 action["port"], action["action"], action["reason"]))

    violations = planner.verify_plan()
    print("\nplan safety:", "OK (no loop at any step)" if not violations else violations)
    print("\nsnapshot written to", out_path)


if __name__ == "__main__":
    main()
