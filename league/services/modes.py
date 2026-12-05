"""Publishing draft modes. Versions are immutable; a change always makes a new row."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml
from django.db import transaction
from django.db.models import Max

from league.domain.engine import dry_run
from league.domain.mode_schema import DraftMode, ModeValidationError, parse_mode
from league.models import Champion, Community, DraftModeVersion


def content_hash(body: object) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _enabled_pool() -> list[int]:
    return list(Champion.objects.filter(is_enabled=True).values_list("pk", flat=True))


def validate_body(body: object) -> None:
    """Raise ModeValidationError with readable paths if this body is not usable right now."""
    dry_run(parse_mode(body), _enabled_pool())


@transaction.atomic
def publish(body: dict[str, object], created_by: Any = None) -> DraftModeVersion:
    """Validate and store a mode. Publishing what the latest version already says returns it:
    the same settings count as the same, however the body spells them (the admin form writes
    every default out, a preset file leaves them unsaid)."""
    mode = parse_mode(body)
    dry_run(mode, _enabled_pool())
    digest = content_hash(body)
    latest = DraftModeVersion.objects.filter(slug=mode.slug).order_by("-version").first()
    if latest is not None and (latest.content_hash == digest or _same(latest.body, mode)):
        return latest
    highest = DraftModeVersion.objects.filter(slug=mode.slug).aggregate(v=Max("version"))["v"] or 0
    return DraftModeVersion.objects.create(
        slug=mode.slug,
        version=highest + 1,
        name=mode.name,
        body=body,
        content_hash=digest,
        created_by=created_by,
    )


def _same(stored: object, mode: DraftMode) -> bool:
    """Whether a stored body sets exactly this mode. Retired settings don't count."""
    try:
        old = parse_mode(stored)
    except ModeValidationError:
        return False
    keep = {"captains": {"checkin_seconds"}}
    return old.model_dump(exclude=keep) == mode.model_dump(exclude=keep)


def load_yaml(path: Path) -> dict[str, object]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


@transaction.atomic
def activate(community_id: int, version_id: int) -> DraftModeVersion:
    """New lobbies use this version, and the queue panel shows it. Live matches keep the
    version they pinned at creation."""
    from league.services.common import render_queue

    version = DraftModeVersion.objects.get(pk=version_id)
    validate_body(version.body)
    community = Community.objects.select_for_update().get(pk=community_id)
    community.active_mode = version
    community.save(update_fields=["active_mode"])
    render_queue(community)
    return version


def latest_versions() -> list[DraftModeVersion]:
    latest: dict[str, DraftModeVersion] = {}
    for version in DraftModeVersion.objects.order_by("slug", "-version"):
        latest.setdefault(version.slug, version)
    return list(latest.values())
