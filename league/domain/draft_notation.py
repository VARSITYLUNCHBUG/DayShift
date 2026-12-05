"""The ban and pick order as the server writes it: `B1 B2 B1 B2 P1 P2x2 P1 ...`.

Each token is one step of a draft mode's `champion_draft.steps`:

- `B` bans, `P` picks.
- `1` is Pick 1's team (the Hidden King, "first"), `2` the other ("second").
- `x2` (up to `x6`) is a double turn: one step that bans or picks that many.
- `@30` gives that step its own seconds per ban or pick, instead of the mode's.

So `P2x2@45` is the second team picking two, with 45 s for each. Pure: no Django.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

_TOKEN = re.compile(r"^(?P<action>[BP])(?P<team>[12])(?:X(?P<count>\d+))?(?:@(?P<seconds>\d+))?$")
_ACTIONS = {"B": "ban", "P": "pick"}
_TEAMS = {"1": "first", "2": "second"}


class NotationError(ValueError):
    pass


def parse_steps(text: str) -> list[dict[str, Any]]:
    """Steps as a draft mode body holds them. Raises NotationError naming the bad token."""
    tokens = text.replace(",", " ").split()
    if not tokens:
        raise NotationError("Give at least one ban or pick, such as B1 B2 P1 P2.")
    steps = []
    for position, raw in enumerate(tokens, 1):
        found = _TOKEN.match(raw.upper())
        if found is None:
            raise NotationError(
                f"Step {position}, {raw!r}: write B or P, then 1 or 2, such as B1 or P2x2@45."
            )
        step: dict[str, Any] = {
            "action": _ACTIONS[found["action"]],
            "team": _TEAMS[found["team"]],
        }
        if found["count"] is not None:
            count = int(found["count"])
            if not 1 <= count <= 6:
                raise NotationError(f"Step {position}, {raw!r}: a turn bans or picks 1 to 6.")
            if count != 1:
                step["count"] = count
        if found["seconds"] is not None:
            step["seconds"] = int(found["seconds"])
        steps.append(step)
    return steps


def format_steps(steps: Iterable[Mapping[str, Any]]) -> str:
    """The notation for a mode body's steps: `parse_steps(format_steps(s)) == s`."""
    tokens = []
    for step in steps:
        token = ("B" if step["action"] == "ban" else "P") + (
            "1" if step["team"] == "first" else "2"
        )
        count = int(step.get("count") or 1)
        if count != 1:
            token += f"x{count}"
        if step.get("seconds"):
            token += f"@{int(step['seconds'])}"
        tokens.append(token)
    return " ".join(tokens)
