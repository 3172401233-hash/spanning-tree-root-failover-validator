"""Shared data model: bridge identifiers, BPDUs, port roles and states."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Tuple

# A port identifier as used inside BPDUs: (port_priority, port_number).
PortID = Tuple[int, int]

#: Sentinel used for "no port" in vector comparisons.
INF_PORT_ID: PortID = (256, 65535)


@dataclass(frozen=True, order=True)
class BridgeID:
    """802.1D bridge identifier: (priority, MAC). Lower is better.

    Tie break: equal priorities are ordered by the MAC address string,
    which gives a deterministic, total order over all bridge IDs.
    """

    priority: int
    mac: str

    def __str__(self) -> str:
        return "%d/%s" % (self.priority, self.mac)


class PortState(enum.Enum):
    """Classic 802.1D port states (forwarding-delay machine)."""

    DISABLED = "disabled"
    BLOCKING = "blocking"
    LISTENING = "listening"
    LEARNING = "learning"
    FORWARDING = "forwarding"


class PortRole(enum.Enum):
    DISABLED = "disabled"
    ROOT = "root"
    DESIGNATED = "designated"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class BPDU:
    """A configuration BPDU (or TCN when ``tcn`` is set).

    ``epoch`` is bumped by the sender on every process restart so that
    receivers can tell post-restart sequence numbers apart from replayed
    pre-restart ones. ``seq`` is monotonically increasing per (sender,
    epoch); together they let receivers drop stale / late BPDUs.
    """

    root: BridgeID
    root_cost: int
    sender: BridgeID
    port_id: PortID
    seq: int
    epoch: int = 0
    message_age: int = 0
    topology_change: bool = False
    tcn: bool = False

    def vector(self) -> tuple:
        """The ordered comparison vector carried by this BPDU."""
        return (self.root, self.root_cost, self.sender, self.port_id)
