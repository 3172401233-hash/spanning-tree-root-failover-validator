"""In-memory STP (802.1D style) state machine and convergence planner.

This package never transmits real BPDUs: every BPDU exchange happens
inside the in-process ``Network`` object. No sockets, no interfaces,
no network namespaces are touched.
"""

from .model import BPDU, BridgeID, PortRole, PortState
from .bridge import STPBridge
from .network import Network
from .planner import ConvergencePlanner

__all__ = [
    "BPDU",
    "BridgeID",
    "PortRole",
    "PortState",
    "STPBridge",
    "Network",
    "ConvergencePlanner",
]
