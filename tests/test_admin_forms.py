"""The admin's settings forms: every draft mode, penalty and rating setting as a real field, checked
where the bot checks it, and no raw JSON anywhere a server owner edits."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.test import Client

from league.admin import config_forms as cf
from league.domain.draft_notation import NotationError, format_steps, parse_steps
from league.domain.mode_schema import DraftMode, parse_mode
from league.domain.openskill_v1 import DEFAULT_PARAMS
from league.models import Community, DraftModeVersion, RatingRun, Season
from league.models.community import DEFAULT_PENALTY_POLICY
from league.services import modes
from tests.test_admin import _form_data

pytestmark = pytest.mark.django_db


@pytest.fixture
def host(league: Community) -> Client:
    user = get_user_model().objects.create_superuser(
        "host", "host@example.test", "pw", discord_user_id=900_000_000_000_000_001
    )
    client = Client()
    client.force_login(user)
    return client


def _post_data(form: Any) -> dict[str, Any]:
    """A form's initial values, as a browser would post them back."""
    data: dict[str, Any] = {}
    for name, field in form.fields.items():
        value = form.initial.get(name, field.initial)
        if value is None:
            continue
        data[name] = [str(v) for v in value] if isinstance(value, list | tuple) else value
    return data


def _presets() -> list[DraftModeVersion]:
    return [
        DraftModeVersion.objects.filter(slug=slug).order_by("-version").first()
        for slug in sorted(cf.preset_slugs())
    ]


# --- The ban and pick notation ----------------------------------------------------------------


def test_the_notation_round_trips_every_preset() -> None:
    for version in _presets():
        assert version is not None
        steps = version.body["champion_draft"]["steps"]
        assert parse_steps(format_steps(steps)) == [
            {k: v for k, v in step.items() if not (k == "count" and v == 1)} for step in steps
        ]


def test_the_notation_reads_doubles_and_own_seconds() -> None:
    assert parse_steps("b1, P2x2@45") == [
        {"action": "ban", "team": "first"},
        {"action": "pick", "team": "second", "count": 2, "seconds": 45},
    ]
    with pytest.raises(NotationError, match="Step 2, 'Q1'"):
        parse_steps("B1 Q1")
    with pytest.raises(NotationError, match="1 to 6"):
        parse_steps("P1x9")


# --- Draft modes --------------------------------------------------------------------------------


def test_the_mode_form_covers_every_setting() -> None:
    """A setting added to the schema has to be added to the form."""
    expected = set()
    for name, info in DraftMode.model_fields.items():
        if name in {"schema_version", "slug"}:
            continue
        model = info.annotation
        if isinstance(model, type) and hasattr(model, "model_fields"):
            expected |= {(name, key) for key in model.model_fields}
        else:
            expected.add(("", name))
    assert expected - cf.RETIRED == set(cf.MODE_FIELDS)


def test_every_preset_round_trips_through_the_form() -> None:
    for version in _presets():
        assert version is not None
        form = cf.DraftModeForm(initial=cf.initial_from_body(version.body))
        data = {**_post_data(form), "slug": f"{version.slug}_copy"}
        bound = cf.DraftModeForm(data)
        assert bound.is_valid(), bound.errors
        copied = parse_mode(bound.cleaned_data["body"])
        original = parse_mode(version.body)
        assert copied.model_dump(exclude={"slug"}) == original.model_dump(exclude={"slug"})


def test_built_in_modes_cannot_be_edited_only_copied(host: Client, league: Community) -> None:
    preset = league.active_mode
    assert preset.slug in cf.preset_slugs()
    url = f"/admin/league/draftmodeversion/{preset.pk}/change/"
    page = host.get(url)
    assert "Copy to a new mode" in page.content.decode()
    data = _form_data(page)
    refused = host.post(url, {**data, "name": "Mine now"})
    assert "built-in mode" in refused.content.decode()
    assert not DraftModeVersion.objects.filter(slug=preset.slug, name="Mine now").exists()
    copy = host.get(f"/admin/league/draftmodeversion/add/?copy_from={preset.pk}")
    form = copy.context["adminform"].form
    assert form.initial["slug"] == f"{preset.slug}_copy"
    saved = host.post("/admin/league/draftmodeversion/add/", _post_data(form))
    assert saved.status_code == 302
    assert DraftModeVersion.objects.filter(slug=f"{preset.slug}_copy").exists()


def test_mode_problems_land_on_their_field() -> None:
    version = _presets()[0]
    assert version is not None
    base = {**_post_data(cf.DraftModeForm(initial=cf.initial_from_body(version.body))), "slug": "x"}
    bad_order = cf.DraftModeForm({**base, "champion_draft__steps": "B1 B2 P1 P2"})
    assert not bad_order.is_valid()
    assert "picks" in str(bad_order.errors["champion_draft__steps"])
    bad_token = cf.DraftModeForm({**base, "champion_draft__steps": "B1 Z2"})
    assert not bad_token.is_valid() and "Z2" in str(bad_token.errors["champion_draft__steps"])
    bad_draft = cf.DraftModeForm({**base, "player_draft__order": "FFFFFFSSSS"})  # 6 and 4.
    assert not bad_draft.is_valid() and "player_draft__order" in bad_draft.errors


def test_saving_the_same_settings_makes_no_new_version() -> None:
    """The form writes every default out where a preset leaves them unsaid: still the same."""
    version = _presets()[0]
    assert version is not None
    custom = modes.publish({**version.body, "slug": "house"})
    form = cf.DraftModeForm(instance=custom)
    bound = cf.DraftModeForm(_post_data(form), instance=custom)
    assert bound.is_valid(), bound.errors
    assert modes.publish(bound.cleaned_data["body"]).pk == custom.pk


# --- Penalty policy -----------------------------------------------------------------------------


def _community_data(host: Client, league: Community) -> tuple[str, dict[str, Any]]:
    url = f"/admin/league/community/{league.pk}/change/"
    return url, _form_data(host.get(url))


def test_the_penalty_policy_is_edited_field_by_field(host: Client, league: Community) -> None:
    url, data = _community_data(host, league)
    assert data["ladders__dodge"] == "60, 360, 1440, 4320, 10080"
    assert "penalty_policy" not in data  # No JSON box.
    data.update({"ladders__dodge": "30, 90", "strikes__dodge": "1", "decay_days": "7"})
    assert host.post(url, data).status_code == 302
    league.refresh_from_db()
    policy = league.penalty_policy
    assert policy["ladders"]["dodge"] == [30, 90]
    assert policy["strikes"]["dodge"] == 1 and policy["decay_days"] == 7
    assert policy["ladders"]["leaver"] == DEFAULT_PENALTY_POLICY["ladders"]["leaver"]


def test_a_bad_penalty_value_is_refused_not_ignored(host: Client, league: Community) -> None:
    url, data = _community_data(host, league)
    before = league.penalty_policy
    refused = host.post(url, {**data, "ladders__leaver": "120, soon"})
    assert refused.status_code == 200 and "whole minutes" in refused.content.decode()
    league.refresh_from_db()
    assert league.penalty_policy == before


def test_an_older_stored_policy_still_loads(host: Client, league: Community) -> None:
    Community.objects.filter(pk=league.pk).update(penalty_policy={"games_per_strike": 5})
    _url, data = _community_data(host, league)
    assert data["games_per_strike"] == 5
    assert data["strikes__leaver"] == DEFAULT_PENALTY_POLICY["strikes"]["leaver"]


# --- Rating parameters --------------------------------------------------------------------------


def _rating_data(**changes: Any) -> dict[str, Any]:
    form = cf.StartSeasonForm()
    return {**_post_data(form), **changes}


def test_unchanged_rating_settings_store_nothing() -> None:
    form = cf.StartSeasonForm(_rating_data())
    assert form.is_valid(), form.errors
    assert cf.rating_overrides(form.cleaned_data) == {}


def test_a_changed_award_keeps_its_whole_group() -> None:
    """Parameters merge over the defaults one level deep, so a group is stored whole."""
    form = cf.StartSeasonForm(_rating_data(awards__win__mvp="1.3"))
    assert form.is_valid(), form.errors
    awards = cf.rating_overrides(form.cleaned_data)["awards"]
    assert awards["win"] == {"mvp": 1.3, "key": DEFAULT_PARAMS["awards"]["win"]["key"]}
    assert awards["loss"] == DEFAULT_PARAMS["awards"]["loss"]


def test_a_season_keeps_its_rating_settings_once_it_has_rated(
    host: Client, league: Community
) -> None:
    season = Season.objects.open_for(league)
    url = f"/admin/league/season/{season.pk}/change/"
    data = _form_data(host.get(url))
    assert host.post(url, {**data, "beta": "3.5"}).status_code == 302
    season.refresh_from_db()
    assert season.rating_params == {"beta": 3.5}
    RatingRun.objects.create(
        idempotency_key="test-run",
        season=season,
        kind="live",
        algo_version="v1",
        created_at=season.started_at,
    )
    page = host.get(url)
    assert page.context["adminform"].form.fields["beta"].disabled
