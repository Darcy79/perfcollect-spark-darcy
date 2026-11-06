"""Parse SmartPerf stdout without depending on a device or a fixed field count."""

from __future__ import annotations

import re


ORDER_LINE = re.compile(r"^order:(\d+)\s+([^=\s]+)=(.*)$")


def parse_rounds(stdout: str) -> list[dict[str, str]]:
    rounds: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw_line in stdout.splitlines():
        match = ORDER_LINE.match(raw_line.strip())
        if match is None:
            continue
        order, key, value = match.groups()
        if order == "0":
            if current is not None:
                rounds.append(current)
            current = {}
        if current is not None:
            current[key] = value.strip()
    if current is not None:
        rounds.append(current)
    return rounds
