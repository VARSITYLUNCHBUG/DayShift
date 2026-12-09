"""Admin forms for everything a server owner configures: draft modes, the penalty policy and a
season's rating parameters. Real fields with labels, limits and help, never raw JSON.

Each form only lays the values out: what they mean is checked where the bot checks it (the mode
schema and dry run, the penalty schema, the season service), and a problem is shown on the field
it's about. The admin only renders fields a form class declares, so each class is built with its
fields declared (`_declare`), from one table per area that a test checks against the schema.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError

from league.domain.draft_notation import NotationError, format_steps, parse_steps
from league.domain.mode_schema import (
    Captains,
    ChampionDraft,
    LobbyCode,
    ModeValidationError,
    PlayerDraft,
    ReadyCheck,
    Results,
    Subs,
)
from league.domain.openskill_v1 import DEFAULT_PARAMS, merged_params
from league.domain.penalty_schema import LADDER_KINDS, STRIKE_KINDS, parse_policy
from league.models import Champion, Community, DraftModeVersion, RatingRun, Season
from league.models.community import effective_penalty_policy
from league.services import modes


def _declare(name: str, base: type, fields: Mapping[str, forms.Field]) -> Any:
    """A form class with these fields declared, so the admin renders them."""
    return type(name, (base,), {key: copy.deepcopy(field) for key, field in fields.items()})


# --- Draft modes --------------------------------------------------------------------------------


def preset_slugs() -> frozenset[str]:
    """The built-in modes `load_presets` publishes from presets/ on every start. They can't be
    edited in the admin (a restart would publish the file again over the edit): copy one."""
    folder = Path(settings.BASE_DIR) / "presets"
    slugs = set()
    for path in folder.glob("*.yaml"):
        body = modes.load_yaml(path)
        if isinstance(body, dict) and body.get("schema_version") == 1 and "slug" in body:
            slugs.add(str(body["slug"]))
    return frozenset(slugs)


def _seconds(label: str, help_text: str = "") -> forms.IntegerField:
    return forms.IntegerField(label=label, min_value=5, max_value=3600, help_text=help_text)


def _whole(label: str, low: int, high: int, help_text: str = "") -> forms.IntegerField:
    return forms.IntegerField(label=label, min_value=low, max_value=high, help_text=help_text)


# Every value a mode sets, as (section, key) -> its field. "" is the top level.
MODE_FIELDS: dict[tuple[str, str], forms.Field] = {
    ("", "name"): forms.CharField(label="Name", max_length=120),
    ("", "team_size"): _whole("Team size", 2, 6, "Players a team, captain included."),
    ("provenance", "source"): forms.CharField(label="Where this format comes from", max_length=200),
    ("provenance", "night_shift_status"): forms.ChoiceField(
        label="Night Shift status",
        choices=[
            ("not_night_shift", "Not Night Shift's"),
            ("confirmed", "Night Shift, confirmed"),
            ("candidate_unconfirmed", "Night Shift candidate, unconfirmed"),
        ],
    ),
    ("ready_check", "seconds"): _seconds("Ready check seconds"),
    ("ready_check", "refill_seconds"): _seconds(
        "Refill seconds", "How long missed spots are offered to the queue before cancelling."
    ),
    ("captains", "vote_seconds"): _seconds("Captain vote seconds"),
    ("captains", "checkin_seconds"): _seconds(
        "Captain check-in seconds",
        "Each captain's time to press I'm here. What happens when it runs out is the Keep "
        "captains after check-in timeout runtime setting.",
    ),
    ("captains", "min_games"): _whole(
        "Captain minimum matches", 0, 500, "Completed matches here before a player can captain."
    ),
    ("captains", "max_strikes"): forms.IntegerField(
        label="Captain strike limit",
        min_value=1,
        max_value=100,
        required=False,
        help_text="A player carrying this many strikes can't captain. Empty: no limit.",
    ),
    ("player_draft", "order"): forms.RegexField(
        label="Player draft order",
        regex=r"^[FSfs]+$",
        help_text="F for the captain who picks first, S for the other, one letter a pick: "
        "FSSFFSSFFS. Each captain picks one fewer than the team size.",
    ),
    ("player_draft", "seconds"): _seconds(
        "Player pick seconds", "Each captain's first pick gets twice this."
    ),
    ("player_draft", "on_timeout"): forms.ChoiceField(
        label="A missed player pick takes",
        choices=[("auto_highest_rating", "The highest rated left"), ("auto_random", "Anyone")],
    ),
    ("champion_draft", "steps"): forms.CharField(
        label="Ban and pick order",
        widget=forms.Textarea(attrs={"rows": 2, "cols": 80}),
        help_text="B bans, P picks; 1 is Pick 1's team (the Hidden King), 2 the other. "
        "x2 is a double turn, @30 gives a step its own seconds. "
        "For example: B1 B2 B1 B2 P1 P2x2 P1 P2 P1 B2 B1 P2 P1x2 P2 P1 P2. "
        "Each team must pick exactly a team's worth.",
    ),
    ("champion_draft", "seconds"): _seconds("Seconds per ban or pick"),
    ("champion_draft", "coinflip_seconds"): _seconds("Coinflip seconds"),
    ("champion_draft", "team_confirm_seconds"): _seconds(
        "Team check seconds", "Captains' time to confirm or swap. A swap starts it again."
    ),
    ("champion_draft", "excluded_champion_ids"): forms.ModelMultipleChoiceField(
        label="Heroes left out of this mode",
        queryset=Champion.objects.order_by("name"),
        required=False,
        widget=forms.SelectMultiple(attrs={"size": 10}),
    ),
    ("lobby_code", "seconds"): _seconds("Lobby code seconds"),
    ("results", "confirm_window_seconds"): _seconds(
        "Result confirm seconds", "Silence after this confirms the report."
    ),
    ("results", "reminder_minutes"): _whole("Report reminder minutes", 1, 600),
    ("results", "staff_escalation_minutes"): _whole("Staff escalation minutes", 1, 1440),
    ("results", "early_leave_minutes"): _whole(
        "Abandonment window minutes", 1, 30, "An abandonment this early can cancel the match."
    ),
    ("results", "early_leave_report_minutes"): _whole("Abandonment report minutes", 1, 120),
    ("results", "early_leave_answer_seconds"): _seconds("Abandonment answer seconds"),
    ("subs", "approve_seconds"): _seconds("Sub approval seconds"),
    ("subs", "name_seconds"): _seconds("Seconds to name a sub"),
    ("subs", "invite_seconds"): _seconds("Seconds for a named sub to accept"),
    ("subs", "offer_seconds"): _seconds("Seconds for each offered player"),
    ("subs", "max_wait_seconds"): _seconds("Most seconds to wait for a sub"),
}
# Settings a mode no longer uses: still accepted in a stored body, never offered.
RETIRED: frozenset[tuple[str, str]] = frozenset()
SECTIONS: dict[str, Any] = {
    "ready_check": ReadyCheck,
    "captains": Captains,
    "player_draft": PlayerDraft,
    "champion_draft": ChampionDraft,
    "lobby_code": LobbyCode,
    "results": Results,
    "subs": Subs,
}
FIELDSET_TITLES = {
    "": "Format",
    "provenance": "Format",
    "ready_check": "Ready check",
    "captains": "Captains",
    "player_draft": "Player draft",
    "champion_draft": "Hero draft",
    "lobby_code": "Lobby",
    "results": "Results",
    "subs": "Subs",
}


def field_name(section: str, key: str) -> str:
    return f"{section}__{key}" if section else key


def mode_fieldsets() -> list[Any]:
    """The admin's fieldsets for a mode, in the table's order."""
    groups: dict[str, list[str]] = {"Format": ["slug"]}
    for section, key in MODE_FIELDS:
        groups.setdefault(FIELDSET_TITLES[section], []).append(field_name(section, key))
    return [(title, {"fields": names}) for title, names in groups.items()]


def _defaults(section: str) -> Mapping[str, Any]:
    model = SECTIONS.get(section)
    if model is None:
        return {}
    return {
        name: info.default for name, info in model.model_fields.items() if not info.is_required()
    }


def initial_from_body(body: Mapping[str, Any]) -> dict[str, Any]:
    """A stored mode body as the form's initial values, defaults filled in."""
    initial: dict[str, Any] = {"slug": body.get("slug", ""), "team_size": 6}
    for section, key in MODE_FIELDS:
        holder = body if not section else (body.get(section) or {})
        value = holder.get(key, _defaults(section).get(key))
        if key == "steps":
            value = format_steps(value or [])
        elif key == "excluded_champion_ids":
            value = list(value or [])
        if value is not None:
            initial[field_name(section, key)] = value
    return initial


class _DraftModeBase(forms.ModelForm):
    slug = forms.RegexField(
        label="Slug",
        regex=r"^[a-z0-9_]+$",
        max_length=64,
        help_text="The mode's lasting ID: lowercase letters, digits and underscores. Set once; "
        "a new slug makes a new mode.",
    )

    class Meta:
        model = DraftModeVersion
        fields: tuple[str, ...] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.locked = False
        if self.instance.pk:
            self.initial.update(initial_from_body(self.instance.body))
            self.fields["slug"].disabled = True
            self.locked = self.instance.slug in preset_slugs()
            if self.locked:
                for item in self.fields.values():
                    item.disabled = True

    def _post_clean(self) -> None:
        """Nothing to copy onto the row: saving publishes a new version from `body` instead
        (the admin's `save_model`), so the row's own checks don't apply."""

    def build_body(self, data: Mapping[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {"schema_version": 1, "slug": data.get("slug")}
        for section, key in MODE_FIELDS:
            value = data.get(field_name(section, key))
            if key == "steps":
                value = parse_steps(str(value or ""))
            elif key == "excluded_champion_ids":
                value = sorted(champion.pk for champion in value or [])
            elif key == "order":
                value = str(value).upper()
            if not section:
                body[key] = value
            elif value is not None or (section, key) == ("captains", "max_strikes"):
                body.setdefault(section, {})[key] = value
        return body

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        if self.locked:
            raise ValidationError(
                "This is a built-in mode, published from presets/ on every start, so it can't "
                "be edited here. Use Copy to a new mode, then change the copy."
            )
        if self.errors:
            return data
        try:
            body = self.build_body(data)
        except NotationError as exc:
            self.add_error(field_name("champion_draft", "steps"), str(exc))
            return data
        try:
            modes.validate_body(body)
        except ModeValidationError as exc:
            for problem in exc.problems:
                self._add_mode_problem(problem)
            return data
        data["body"] = body
        return data

    def _add_mode_problem(self, problem: str) -> None:
        """Put a schema problem ("champion_draft.steps.3.count: ...") on its field."""
        path, _, message = problem.partition(": ")
        parts = path.split(".")
        name = field_name(parts[0], parts[1]) if len(parts) > 1 else parts[0]
        if name in self.fields:
            self.add_error(name, message or problem)
        else:
            self.add_error(None, problem)


DraftModeForm = _declare(
    "DraftModeForm",
    _DraftModeBase,
    {field_name(section, key): field for (section, key), field in MODE_FIELDS.items()},
)


# --- Penalty policy -----------------------------------------------------------------------------

KIND_LABELS = {
    "missed_ready": "Missed ready check",
    "dodge": "Dodge",
    "leaver": "Leaver",
    "false_report": "False report",
    "manual": "Staff cooldown (/ban add)",
}
RETROACTIVE = "Applies at once to everyone's strikes, including ones already given."


def _penalty_fields() -> dict[str, forms.Field]:
    fields: dict[str, forms.Field] = {}
    for kind in STRIKE_KINDS:
        fields[f"strikes__{kind}"] = forms.IntegerField(
            label=f"{KIND_LABELS[kind]}: strikes",
            min_value=0,
            max_value=20,
            help_text="Strikes this adds to the player's record.",
        )
    for kind in LADDER_KINDS:
        fields[f"ladders__{kind}"] = forms.CharField(
            label=f"{KIND_LABELS[kind]}: cooldown minutes",
            help_text="Minutes by rung, separated by commas. A clean record gets the first; each "
            "strike already carried, of any kind, moves one rung up.",
        )
    fields["games_per_strike"] = forms.IntegerField(
        label="Clean matches to remove a strike", min_value=1, max_value=100, help_text=RETROACTIVE
    )
    fields["decay_days"] = forms.IntegerField(
        label="Days without an offence to remove a strike",
        min_value=1,
        max_value=365,
        help_text=RETROACTIVE,
    )
    fields["max_strikes"] = forms.IntegerField(
        label="Most strikes a player can carry", min_value=1, max_value=100
    )
    return fields


PENALTY_FIELDS = _penalty_fields()


def penalty_initial(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    policy = effective_penalty_policy(dict(stored or {}))
    ladders = policy.get("ladders") or {}
    strikes = policy.get("strikes") or {}
    assert isinstance(ladders, dict) and isinstance(strikes, dict)
    initial: dict[str, Any] = {
        "games_per_strike": policy.get("games_per_strike"),
        "decay_days": policy.get("decay_days"),
        "max_strikes": policy.get("max_strikes"),
    }
    for kind in STRIKE_KINDS:
        initial[f"strikes__{kind}"] = strikes.get(kind, 0)
    for kind in LADDER_KINDS:
        initial[f"ladders__{kind}"] = ", ".join(str(value) for value in ladders.get(kind, []))
    return initial


def _minutes_list(raw: str) -> list[int]:
    try:
        values = [int(part) for part in raw.replace(",", " ").split()]
    except ValueError as exc:
        raise ValidationError("Give whole minutes, separated by commas: 5, 15, 60.") from exc
    if not values:
        raise ValidationError("Give at least one cooldown.")
    return values


class _CommunityBase(forms.ModelForm):
    """A server's name and active mode, and its penalty policy setting by setting. Saving checks
    the whole policy and stores it; strikes already given keep what they were given."""

    class Meta:
        model = Community
        fields: tuple[str, ...] = ("name", "active_mode")
        help_texts = {  # noqa: RUF012
            "active_mode": "The latest version of each mode. New lobbies use it; live matches "
            "keep the version they started with.",
        }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.initial.update(penalty_initial(getattr(self.instance, "penalty_policy", None)))
        ids = [version.pk for version in modes.latest_versions()]
        if self.instance.pk and self.instance.active_mode_id:
            ids.append(self.instance.active_mode_id)
        if "active_mode" in self.fields:
            field = self.fields["active_mode"]
            assert isinstance(field, forms.ModelChoiceField)
            field.queryset = DraftModeVersion.objects.filter(pk__in=ids).order_by("slug")

    def clean_active_mode(self) -> DraftModeVersion:
        version: DraftModeVersion = self.cleaned_data["active_mode"]
        if "active_mode" in self.changed_data:
            try:
                modes.validate_body(version.body)
            except ModeValidationError as exc:
                raise ValidationError(exc.problems) from exc
        return version

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        ladders: dict[str, list[int]] = {}
        for kind in LADDER_KINDS:
            name = f"ladders__{kind}"
            if name in data:
                try:
                    ladders[kind] = _minutes_list(str(data[name]))
                except ValidationError as exc:
                    self.add_error(name, exc)
        if self.errors:
            return data
        policy = {
            "ladders": ladders,
            "strikes": {kind: data[f"strikes__{kind}"] for kind in STRIKE_KINDS},
            "games_per_strike": data["games_per_strike"],
            "decay_days": data["decay_days"],
            "max_strikes": data["max_strikes"],
        }
        try:
            parse_policy(policy)
        except ValueError as exc:
            self.add_error(None, str(exc))
            return data
        self.instance.penalty_policy = policy
        return data


CommunityForm = _declare("CommunityForm", _CommunityBase, PENALTY_FIELDS)
PENALTY_FIELDSETS: Any = [
    (
        "Strikes per offence",
        {"fields": [f"strikes__{kind}" for kind in STRIKE_KINDS]},
    ),
    (
        "Cooldowns",
        {"fields": [f"ladders__{kind}" for kind in LADDER_KINDS]},
    ),
    (
        "Working strikes off",
        {"fields": ["games_per_strike", "decay_days", "max_strikes"]},
    ),
]


# --- Rating parameters --------------------------------------------------------------------------

RATING_FIELDS: dict[str, tuple[str, str]] = {
    "mu": ("Starting skill (mu)", "Where a new player starts."),
    "sigma": ("Starting uncertainty (sigma)", "How unsure a new rating is."),
    "beta": ("Performance spread (beta)", "How much one match's result varies by luck."),
    "tau": ("Drift (tau)", "Uncertainty added before each match, so ratings keep moving."),
    "cap_mu": ("Placement cap", "Most skill one placement match can move."),
    "award_cap": ("Award cap", "Largest share an MVP or key-player award can move a result."),
    "sigma_floor": ("Uncertainty floor", "Inactivity never takes uncertainty below this."),
    "decay_days": ("Inactivity days", "Days without a match before uncertainty grows."),
    "decay_step": ("Inactivity step", "Uncertainty added for each further stretch."),
    "decay_max": ("Inactivity most", "The most inactivity can add."),
    "display_scale": ("Display scale", "Shown rating = (mu - 3 sigma) times this."),
    "placement_games": ("Placement matches", "Matches before the cap stops and awards start."),
    "farming_min_games": ("Anti-farming matches", "Matches before MVP farming is checked."),
    "farming_ratio": ("Anti-farming ratio", "An MVP rate this far above chance freezes awards."),
    "mvp_expected": ("Expected MVP rate", "One in twelve, for a 6v6."),
}
# Values inside the nested groups, as (group, key, inner key).
NESTED_RATING_FIELDS: dict[tuple[str, str, str], str] = {
    ("awards", "win", "mvp"): "Award on a win: MVP",
    ("awards", "win", "key"): "Award on a win: key player",
    ("awards", "loss", "mvp"): "Award on a loss: MVP",
    ("awards", "loss", "key"): "Award on a loss: key player",
    ("seeds", "new", ""): "Staff seed: new player (mu)",
    ("seeds", "mid", ""): "Staff seed: mid (mu)",
    ("seeds", "high", ""): "Staff seed: high (mu)",
}


def _nested_name(path: tuple[str, str, str]) -> str:
    return "__".join(part for part in path if part)


def _nested_value(params: Mapping[str, Any], path: tuple[str, str, str]) -> Any:
    value: Any = params
    for part in path:
        if part:
            value = value[part]
    return value


def _tiers_text(tiers: list[list[Any]]) -> str:
    return ", ".join(f"{name} {floor}" for name, floor in tiers)


def parse_tiers(raw: str) -> list[list[Any]]:
    tiers: list[list[Any]] = []
    for part in raw.split(","):
        words = part.split()
        if not words:
            continue
        try:
            floor = float(words[-1])
        except ValueError as exc:
            raise ValidationError(f"{part.strip()!r}: give a name, then its floor.") from exc
        name = " ".join(words[:-1])
        if not name:
            raise ValidationError(f"{part.strip()!r}: give the tier a name.")
        tiers.append([name, int(floor) if floor.is_integer() else floor])
    if not tiers:
        raise ValidationError("Give at least one tier.")
    floors = [floor for _name, floor in tiers]
    if floors != sorted(floors):
        raise ValidationError("List tiers from the lowest floor up.")
    return tiers


def _rating_fields() -> dict[str, forms.Field]:
    fields: dict[str, forms.Field] = {}
    for key, (label, help_text) in RATING_FIELDS.items():
        default = DEFAULT_PARAMS[key]
        help_text = f"{help_text} Default {default:g}."
        if isinstance(default, int):
            fields[key] = forms.IntegerField(
                label=label, min_value=0, max_value=100_000, help_text=help_text
            )
        else:
            fields[key] = forms.FloatField(label=label, min_value=0, help_text=help_text)
    for path, label in NESTED_RATING_FIELDS.items():
        default = _nested_value(DEFAULT_PARAMS, path)
        fields[_nested_name(path)] = forms.FloatField(
            label=label, min_value=0, help_text=f"Default {default:g}."
        )
    fields["tiers"] = forms.CharField(
        label="Tiers",
        help_text="Each tier's name and floor (shown rating before scaling), lowest first. "
        f"Default: {_tiers_text(DEFAULT_PARAMS['tiers'])}.",
    )
    return fields


RATING_FORM_FIELDS = _rating_fields()


def rating_initial(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    params = merged_params(stored or {})
    initial: dict[str, Any] = {key: params[key] for key in RATING_FIELDS}
    for path in NESTED_RATING_FIELDS:
        initial[_nested_name(path)] = _nested_value(params, path)
    initial["tiers"] = _tiers_text(params["tiers"])
    return initial


def rating_overrides(data: Mapping[str, Any]) -> dict[str, Any]:
    """What a season stores: only what differs from the defaults, so it keeps following any
    default it didn't change. A group (awards, seeds) is stored whole once anything in it
    changes, as the parameters are merged over the defaults one level deep."""
    out: dict[str, Any] = {}
    for key in RATING_FIELDS:
        if data[key] != DEFAULT_PARAMS[key]:
            out[key] = data[key]
    groups: dict[str, Any] = {
        "awards": copy.deepcopy(DEFAULT_PARAMS["awards"]),
        "seeds": dict(DEFAULT_PARAMS["seeds"]),
    }
    for path in NESTED_RATING_FIELDS:
        group, sub, leaf = path
        if leaf:
            groups[group][sub][leaf] = data[_nested_name(path)]
        else:
            groups[group][sub] = data[_nested_name(path)]
    for group, value in groups.items():
        if value != DEFAULT_PARAMS[group]:
            out[group] = value
    if data["tiers"] != DEFAULT_PARAMS["tiers"]:
        out["tiers"] = data["tiers"]
    return out


class _RatingMixin:
    cleaned_data: dict[str, Any]

    def clean_tiers(self) -> list[list[Any]]:
        return parse_tiers(str(self.cleaned_data["tiers"]))


class _StartSeasonBase(_RatingMixin, forms.Form):
    """The next season's rating parameters, filled in with the defaults."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            self.initial.update(rating_initial(None))


StartSeasonForm = _declare("StartSeasonForm", _StartSeasonBase, RATING_FORM_FIELDS)


class _SeasonBase(_RatingMixin, forms.ModelForm):
    """A season's name and rating parameters. The parameters are fixed once it rates a match."""

    class Meta:
        model = Season
        fields: tuple[str, ...] = ("name",)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.initial.update(rating_initial(getattr(self.instance, "rating_params", None)))
        # Replays must reproduce history, so a season that has rated anything keeps its values.
        self.frozen = (
            bool(self.instance.pk) and RatingRun.objects.filter(season=self.instance).exists()
        )
        if self.frozen:
            for name in RATING_FORM_FIELDS:
                self.fields[name].disabled = True

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        if not self.frozen and not self.errors:
            self.instance.rating_params = rating_overrides(data)
        return data


SeasonForm = _declare("SeasonForm", _SeasonBase, RATING_FORM_FIELDS)
RATING_FIELDSETS: Any = [
    ("Ratings", {"fields": [*RATING_FIELDS, "tiers"]}),
    ("Awards and staff seeds", {"fields": [_nested_name(path) for path in NESTED_RATING_FIELDS]}),
]
