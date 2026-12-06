"""The rating cutover in the admin: the preview, its weights, and the switch.

A cutover appears here once the Steam link deadline (Runtime settings) passes. Its page lists
every player with their NeatQueue points, their current rating and the rating they'd start the
new season with, and why. Changing the weights and saving recomputes the preview from the stored
stats. Confirm cutover is the switch: a new season, everyone seeded, NeatQueue off."""

from __future__ import annotations

import csv
from decimal import Decimal
from typing import Any

from django import forms
from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponse
from django.template.response import TemplateResponse

from league.domain.errors import DomainError
from league.domain.openskill_v1 import display, merged_params
from league.models import CutoverEntry, InterimRating, PlayerRating, RatingCutover, Season
from league.models.cutover import OPEN_STATES, CutoverState, EntryStatus
from league.services import cutover as cutover_service

WEIGHT_FIELDS = (
    "weight_win_rate",
    "weight_kda",
    "weight_damage",
    "weight_souls",
    "weight_objectives",
)


class CutoverForm(forms.ModelForm):
    class Meta:
        model = RatingCutover
        fields = ("min_matches", "spread", *WEIGHT_FIELDS)
        labels = {  # noqa: RUF012
            "weight_win_rate": "Weight: win rate",
            "weight_kda": "Weight: KDA",
            "weight_damage": "Weight: damage per minute",
            "weight_souls": "Weight: souls per minute",
            "weight_objectives": "Weight: objective damage per minute",
        }

    def clean(self) -> dict[str, Any]:
        super().clean()
        data = self.cleaned_data
        if any((data.get(name) or 0) < 0 for name in WEIGHT_FIELDS):
            raise forms.ValidationError("Weights can't be negative.")
        if not any(data.get(name) for name in WEIGHT_FIELDS):
            raise forms.ValidationError("Give at least one stat some weight.")
        if (data.get("spread") or 0) < 0:
            self.add_error("spread", "The spread can't be negative.")
        return data


class _Shown:
    """Per-page lookups for the preview rows, so each row doesn't query on its own."""

    def __init__(self, cutover: RatingCutover) -> None:
        season = Season.objects.open_for(cutover.community)
        self.points = dict(
            InterimRating.objects.filter(season=season).values_list("player_id", "points")
        )
        self.rating = dict(
            PlayerRating.objects.filter(season=season).values_list("player_id", "rating")
        )
        self.params = merged_params({})


class CutoverEntryInline(admin.TabularInline):
    model = CutoverEntry
    extra = 0
    can_delete = False
    fields = (
        "player",
        "account_id",
        "status",
        "matches",
        "neatqueue_points",
        "rating_now",
        "rating_after",
        "score",
    )
    readonly_fields = fields
    ordering = ("-score",)
    verbose_name_plural = "Preview: each player's starting rating"

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def _shown(self, entry: CutoverEntry) -> _Shown:
        cache = getattr(self, "_cache", None)
        if cache is None or cache[0] != entry.cutover_id:
            cache = (entry.cutover_id, _Shown(entry.cutover))
            self._cache = cache
        return cache[1]

    @admin.display(description="Matches")
    def matches(self, entry: CutoverEntry) -> Any:
        return entry.stats.get("matches", "-") if entry.stats else "-"

    @admin.display(description="NeatQueue points")
    def neatqueue_points(self, entry: CutoverEntry) -> Any:
        return self._shown(entry).points.get(entry.player_id, "-")

    @admin.display(description="Rating now")
    def rating_now(self, entry: CutoverEntry) -> Any:
        return self._shown(entry).rating.get(entry.player_id, "-")

    @admin.display(description="Starts at")
    def rating_after(self, entry: CutoverEntry) -> Any:
        params = self._shown(entry).params
        if entry.status == EntryStatus.FETCHED and entry.mu is not None and entry.sigma is not None:
            return display(entry.mu, entry.sigma, params)
        if entry.status == EntryStatus.PENDING:
            return "-"
        start = display(Decimal(str(params["mu"])), Decimal(str(params["sigma"])), params)
        return f"{start} (default)"


@admin.register(RatingCutover)
class RatingCutoverAdmin(admin.ModelAdmin):
    form = CutoverForm
    inlines = (CutoverEntryInline,)
    list_display = ("community", "deadline", "state", "created_at", "confirmed_at")
    actions = ("confirm_cutover", "refetch_stats", "cancel_cutover", "export_csv")
    readonly_fields = (
        "community",
        "deadline",
        "state",
        "counts",
        "computed_at",
        "confirmed_at",
        "confirmed_by",
        "season",
        "window_days",
    )
    fieldsets = (
        (None, {"fields": ("community", "deadline", "state", "counts", "computed_at")}),
        (
            "The formula",
            {
                "description": "Public match stats only, never rank: each stat is compared with "
                "the server's other players, weighted, and turned into a starting skill. "
                "Saving recomputes the preview from the stats already fetched.",
                "fields": ("window_days", "min_matches", "spread", *WEIGHT_FIELDS),
            },
        ),
        ("Done", {"fields": ("confirmed_at", "confirmed_by", "season")}),
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # One starts by itself at the Steam link deadline.

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def get_readonly_fields(self, request: HttpRequest, obj: Any = None) -> Any:
        fields = list(self.readonly_fields)
        if obj is not None and obj.state not in OPEN_STATES:
            fields += ["min_matches", "spread", *WEIGHT_FIELDS]
        return fields

    @admin.display(description="Players")
    def counts(self, obj: RatingCutover) -> str:
        rows = obj.entries.values_list("status", flat=True)
        tally: dict[str, int] = {}
        for status in rows:
            tally[status] = tally.get(status, 0) + 1
        labels = dict(EntryStatus.choices)
        return ", ".join(f"{labels[key]}: {count}" for key, count in sorted(tally.items())) or "-"

    def save_model(self, request: HttpRequest, obj: RatingCutover, form: Any, change: bool) -> None:
        super().save_model(request, obj, form, change)
        if obj.state in OPEN_STATES:
            cutover_service.recompute(obj)

    def _one(self, request: HttpRequest, queryset: QuerySet[RatingCutover]) -> RatingCutover | None:
        if queryset.count() != 1:
            self.message_user(request, "Choose one cutover.", messages.ERROR)
            return None
        return queryset.get()

    @admin.action(description="Confirm cutover: new season, everyone seeded, NeatQueue off")
    def confirm_cutover(
        self, request: HttpRequest, queryset: QuerySet[RatingCutover]
    ) -> HttpResponse | None:
        chosen = self._one(request, queryset)
        if chosen is None:
            return None
        if "confirm" not in request.POST:
            context = {
                **self.admin_site.each_context(request),
                "title": f"Confirm the rating cutover for {chosen.community}",
                "opts": self.model._meta,
                "cutover": chosen,
                "counts": self.counts(chosen),
                "live": cutover_service.live_matches(chosen.community_id),
                "ready": chosen.state == CutoverState.READY,
            }
            return TemplateResponse(request, "admin/league/ratingcutover/confirm.html", context)
        try:
            season = cutover_service.confirm(chosen.pk, request.user)  # type: ignore[arg-type]
        except DomainError as exc:
            self.message_user(request, exc.message, messages.ERROR)
            return None
        self.message_user(
            request, f"Cut over: {season.name} has started, everyone seeded. NeatQueue is off."
        )
        return None

    @admin.action(description="Fetch again for players with no stats")
    def refetch_stats(self, request: HttpRequest, queryset: QuerySet[RatingCutover]) -> None:
        chosen = self._one(request, queryset)
        if chosen is None:
            return
        try:
            count = cutover_service.refetch(chosen.pk)
        except DomainError as exc:
            self.message_user(request, exc.message, messages.ERROR)
            return
        self.message_user(request, f"Fetching again for {count} players.")

    @admin.action(description="Cancel cutover (nothing changes)")
    def cancel_cutover(self, request: HttpRequest, queryset: QuerySet[RatingCutover]) -> None:
        chosen = self._one(request, queryset)
        if chosen is None:
            return
        try:
            cutover_service.cancel(chosen.pk)
        except DomainError as exc:
            self.message_user(request, exc.message, messages.ERROR)
            return
        self.message_user(
            request,
            "Cancelled. Set a new Steam link deadline in Runtime settings to start another.",
        )

    @admin.action(description="Download the preview as CSV")
    def export_csv(self, request: HttpRequest, queryset: QuerySet[RatingCutover]) -> HttpResponse:
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="rating-cutover.csv"'
        writer = csv.writer(response)
        writer.writerow(
            ["cutover", "player", "account_id", "status", "matches", "score", "mu", "sigma",
             "rating_after"]
        )  # fmt: skip
        inline = CutoverEntryInline(RatingCutover, self.admin_site)
        for chosen in queryset:
            for entry in chosen.entries.select_related("player"):
                writer.writerow(
                    [
                        chosen.pk,
                        entry.player.display_name,
                        entry.account_id or "",
                        entry.get_status_display(),
                        inline.matches(entry),
                        entry.score if entry.score is not None else "",
                        entry.mu if entry.mu is not None else "",
                        entry.sigma if entry.sigma is not None else "",
                        inline.rating_after(entry),
                    ]
                )
        return response
