"""JSON persistence for topology snapshots / run records."""

from __future__ import annotations

import json
from typing import Optional


def save_run(record: dict, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2, sort_keys=True, ensure_ascii=False)


def load_run(path: Optional[str]) -> dict:
    if path is None:
        raise ValueError("snapshot path is required")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)
