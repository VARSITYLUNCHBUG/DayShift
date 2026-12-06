"""A server's penalty policy, checked. Stored as JSON on the community (`penalty_policy`) and read
over the defaults (`effective_penalty_policy`); this is what the admin form saves through, so a
bad value is refused rather than quietly falling back."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

# The offences with a cooldown ladder. A staff "manual" cooldown has strikes but no ladder.
LADDER_KINDS = ("missed_ready", "dodge", "leaver", "false_report")
STRIKE_KINDS = (*LADDER_KINDS, "manual")

Minutes = Annotated[int, Field(ge=1, le=525_600)]  # Up to a year.


class PenaltyPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    ladders: dict[str, Annotated[list[Minutes], Field(min_length=1, max_length=20)]]
    strikes: dict[str, Annotated[int, Field(ge=0, le=20)]]
    games_per_strike: Annotated[int, Field(ge=1, le=100)]
    decay_days: Annotated[int, Field(ge=1, le=365)]
    max_strikes: Annotated[int, Field(ge=1, le=100)]

    @model_validator(mode="after")
    def _known_kinds(self) -> PenaltyPolicy:
        if set(self.ladders) != set(LADDER_KINDS):
            raise ValueError(f"ladders: give one for each of {', '.join(LADDER_KINDS)}")
        if set(self.strikes) != set(STRIKE_KINDS):
            raise ValueError(f"strikes: give one for each of {', '.join(STRIKE_KINDS)}")
        return self


def parse_policy(data: object) -> PenaltyPolicy:
    """The policy, or ValueError listing every problem as "path: message"."""
    try:
        return PenaltyPolicy.model_validate(data)
    except ValidationError as exc:
        problems = []
        for error in exc.errors():
            path = ".".join(str(part) for part in error["loc"])
            message = error["msg"].removeprefix("Value error, ")
            problems.append(f"{path}: {message}" if path else message)
        raise ValueError("; ".join(problems)) from exc
