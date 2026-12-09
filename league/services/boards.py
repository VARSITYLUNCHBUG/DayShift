"""Read models for what the bot displays. Plain dataclasses, so renderers need no database."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from django.db.models import Max

from league.domain.draft_plan import PlanStep, build_plan, player_draft_length, team_for_role
from league.domain.engine import TERMINAL, Status, coinflip_options, draft_name, pick_gif
from league.domain.mode_schema import parse_mode
from league.models import (
    Champion,
    Community,
    Match,
    MatchAward,
    Player,
    PlayerMatchStat,
    PlayerRating,
    QueueEntry,
    RatingEvent,
    ResultSubmission,
    Season,
)
from league.models.matches import MatchKind
from league.models.subs import UNRESOLVED, OfferSource, OfferStatus, SubRequest, SubStatus
from league.services import awards as award_service
from league.services import interim, leaderboards, ocr, ratings, runtime, standing, swaps
from league.services.gifs import draft_gifs
from league.services.ratings import match_deltas
from league.services.subs import SUBBABLE


def team_name(captain: str) -> str:
    """The only name players ever see for a team. A and B stay internal."""
    return f"{captain}'s Team"


def captain_names(match: Match) -> dict[str, str]:
    """Team key to captain name, for a match with captains on its roster."""
    rows = match.participants.filter(is_captain=True, removed_reason="").exclude(team="")
    return dict(rows.values_list("team", "player__display_name"))


def outcome_label(match: Match, outcome: str) -> str:
    """Words for a stored outcome: a team's name, or "void"."""
    name = captain_names(match).get(outcome)
    return team_name(name) if name else outcome


@dataclass(frozen=True, slots=True)
class PlayerLine:
    player_id: int
    discord_user_id: int
    name: str
    rating: int
    team: str = ""
    is_captain: bool = False
    is_ready: bool = False
    # A teammate the captain handed the hero draft to: they ban and pick the team's heroes.
    is_hero_drafter: bool = False
    captain_ok: bool = True  # Can be voted captain under the mode's rule.
    captain_note: str = ""  # Why not, such as "2/5 matches".

    @property
    def rating_label(self) -> str:
        """Player lists show the rating alone; placement progress is in /stats."""
        return str(self.rating)


@dataclass(frozen=True, slots=True)
class DraftLine:
    action: str
    team: str
    label: str
    auto: bool
    random_choice: bool = False
    emoji: str = ""  # A champion's plain emoji, shown when it has no custom one.
    emoji_id: int | None = None  # Its custom hero icon.


@dataclass(frozen=True, slots=True)
class SubLine:
    """One sub request still in play, as the board shows it."""

    id: int
    status: str
    leaving_name: str
    team: str
    requested_by_name: str
    is_self: bool
    deadline_at: datetime
    name_until: datetime | None = None
    offer_name: str = ""
    offer_from_queue: bool = False
    offer_from_prio: bool = False
    offer_deadline_at: datetime | None = None
    reason: str = "sub_out"


@dataclass(frozen=True, slots=True)
class SwapLine:
    """A captain's swap offer, waiting for the other captain."""

    id: int
    requested_by_name: str
    give_name: str
    take_name: str
    deadline_at: datetime


@dataclass(frozen=True, slots=True)
class ChampionOption:
    id: int
    name: str
    emoji_id: int | None = None
    taken: bool = False  # Banned or picked. It stays on the grid, so nothing shifts.
    unicode_emoji: str = ""  # Shown when there's no custom emoji.


@dataclass(slots=True)
class BoardState:
    match_id: int
    status: str
    mode_name: str
    is_candidate_format: bool
    deadline_at: datetime | None
    step_index: int
    players: list[PlayerLine]
    actions: list[DraftLine] = field(default_factory=list)
    acting_team: str = ""
    acting_captain_name: str = ""
    step_action: str = ""
    steps_total: int = 0
    turn_position: int = 0
    turn_total: int = 0
    champions: list[ChampionOption] = field(default_factory=list)
    hidden_king_team: str = ""
    champion_first_pick: str = ""
    # The captain coinflip: the winner's team, each captain's choice, and the buttons on turn.
    coinflip_winner: str = ""
    coinflip_winner_choice: str = ""
    coinflip_loser_choice: str = ""
    coinflip_options: tuple[str, ...] = ()
    host_name: str = ""
    lobby_code: str = ""
    winner: str = ""
    reported_winner: str = ""
    reported_by: str = ""
    deltas: dict[int, int] = field(default_factory=dict)
    is_terminal: bool = False
    captains: dict[str, str] = field(default_factory=dict)
    closes_at: datetime | None = None
    subs: list[SubLine] = field(default_factory=list)
    on_hold: bool = False
    can_request_sub: bool = False
    # Captains can swap two players between their teams, and one swap may be waiting.
    can_swap: bool = False
    swap: SwapLine | None = None
    # Who acts after this step, when it isn't more of the same.
    next_captain_name: str = ""
    next_action: str = ""
    # Who has voted in the captain vote so far.
    voted_ids: frozenset[int] = frozenset()
    # Captains who have pressed I'm here.
    checked_in_ids: frozenset[int] = frozenset()
    keep_captains_on_timeout: bool = False
    teams_confirmed_ids: frozenset[int] = frozenset()  # Captains who pressed Teams ready.
    # Hero draft captains are on for this match, from the coinflip to the end of the hero draft.
    hero_draft: bool = False
    # Who has asked to draft heroes, per team, waiting for their leader. Names only: the board
    # never shows anyone's hero preference text.
    hero_asking: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Who has asked to take over a team at captain check-in, per team.
    captain_asking: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Completed matches a player needs before they can captain. 0 means anyone can.
    captain_min_games: int = 0
    # Team A's chance of winning once both teams are drafted, from current ratings.
    win_chance_a: float | None = None
    # deadlock-api lobbies: its bot makes and hosts them, and a captain presses Start. If it
    # can't, the host makes one and enters the code.
    api_lobby_failed: bool = False
    api_lobby: bool = False
    api_started: bool = False
    api_leaves_at: datetime | None = None
    # Abandonment: whether a leader can report one now, and a report waiting for the other team
    # or staff.
    early_leave_open: bool = False
    early_leave_name: str = ""
    early_leave_by: str = ""
    early_leave_status: str = ""
    early_leave_minutes: int = 5
    # The draft summary: a name for the draft and a GIF.
    draft_name: str = ""
    gif_url: str | None = None
    # Bebot's turn strip: (action, side) for each ban and pick, and the one on turn.
    champion_steps: tuple[tuple[str, str], ...] = ()
    champion_step: int | None = None
    # "ranked" or "scrim". A scrim shows Bebot's screens only, in a public channel.
    kind: str = "ranked"
    # The match this one restarted, keeping its lobby.
    restarted_from: int | None = None

    @property
    def is_scrim(self) -> bool:
        return self.kind == "scrim"

    @property
    def hold_until(self) -> datetime | None:
        """When the match is cancelled if no sub has come in."""
        open_rows = [line.deadline_at for line in self.subs if line.status == SubStatus.OPEN]
        return min(open_rows) if open_rows else None

    @property
    def available_champions(self) -> list[ChampionOption]:
        return [champion for champion in self.champions if not champion.taken]

    def team_name(self, team: str) -> str:
        return team_name(self.captains.get(team, "Captain"))

    def side_of(self, team: str) -> str:
        """ "hk" or "am", once the coinflip has set the sides."""
        return "hk" if team == self.hidden_king_team else "am"

    @property
    def side_order(self) -> tuple[str, str]:
        """The teams in Bebot's order: The Hidden King's first."""
        return ("A", "B") if self.hidden_king_team != "B" else ("B", "A")


def _turn_progress(plan: tuple[PlanStep, ...], index: int) -> tuple[int, int]:
    """Where this step sits: within a captain's run of player picks, or among all bans or picks."""
    step = plan[index]
    if step.action != "player_pick":
        same = [other.index for other in plan if other.action == step.action]
        return same.index(index) + 1, len(same)

    def same_captain(other: PlanStep) -> bool:
        return other.action == "player_pick" and other.role == step.role

    start = index
    while start > 0 and same_captain(plan[start - 1]):
        start -= 1
    end = index
    while end + 1 < len(plan) and same_captain(plan[end + 1]):
        end += 1
    return index - start + 1, end - start + 1


def board_state(match_id: int) -> BoardState:
    match = Match.objects.select_related(
        "mode_version", "season", "lobby_code_host", "community"
    ).get(pk=match_id)
    mode = match.mode
    participants = match.participants.filter(removed_reason="").select_related("player")
    players = []
    ratings_shown = leaderboards.shown(match.season, [p.player_id for p in participants])
    for participant in participants:
        rating = ratings_shown[participant.player_id].rating
        players.append(
            PlayerLine(
                player_id=participant.player_id,
                discord_user_id=participant.player.discord_user_id,
                name=participant.player.display_name,
                rating=rating,
                team=participant.team,
                is_captain=participant.is_captain,
                is_ready=participant.ready_at is not None,
            )
        )
    players.sort(key=lambda line: (-line.rating, line.name.lower()))

    state = BoardState(
        match_id=match.pk,
        status=match.status,
        mode_name=mode.name,
        is_candidate_format=mode.provenance.night_shift_status == "candidate_unconfirmed",
        deadline_at=match.deadline_at,
        step_index=match.step_index,
        players=players,
        hidden_king_team=match.hidden_king_team,
        champion_first_pick=match.champion_first_pick,
        kind=match.kind,
        restarted_from=match.restarted_from_id,
        coinflip_winner=match.coinflip_winner,
        coinflip_winner_choice=match.coinflip_winner_choice,
        coinflip_loser_choice=match.coinflip_loser_choice,
        coinflip_options=(
            coinflip_options(match.coinflip_winner_choice, ranked=match.kind != MatchKind.SCRIM)
            if match.status == Status.COINFLIP
            else ()
        ),
        lobby_code=match.lobby_code,
        winner=match.winner,
        is_terminal=match.status in TERMINAL,
    )
    state.captains = {p.team: p.name for p in players if p.is_captain and p.team}
    _hero_draft(state, match)
    players = state.players
    team_a = [p.player_id for p in players if p.team == "A"]
    team_b = [p.player_id for p in players if p.team == "B"]
    if len(team_a) == len(team_b) == mode.team_size and match.status not in TERMINAL:
        state.win_chance_a = ratings.expected_win(match.season, team_a, team_b)
    if match.ended_at is not None:
        close_after = runtime.of(match.community_id).match_channel_close_minutes
        state.closes_at = match.ended_at + timedelta(minutes=close_after)
    if match.lobby_code_host is not None:
        state.host_name = match.lobby_code_host.display_name

    champion_names = dict(Champion.objects.values_list("pk", "name"))
    champion_emojis = dict(Champion.objects.values_list("pk", "unicode_emoji"))
    champion_icons = dict(Champion.objects.values_list("pk", "discord_emoji_id"))
    actions = match.draft_actions.select_related("target_player").order_by("step_index")
    for action in actions:
        if action.target_player is not None:
            label = action.target_player.display_name
        elif action.target_champion_id is not None:
            label = champion_names.get(action.target_champion_id, str(action.target_champion_id))
        else:
            label = "skipped"
        state.actions.append(
            DraftLine(
                action.action,
                action.team,
                label,
                action.source == "timeout",
                action.random_choice,
                emoji=champion_emojis.get(action.target_champion_id or 0, "") or "",
                # The same rule as the grid's buttons: only where the bot may use them.
                emoji_id=champion_icons.get(action.target_champion_id or 0)
                if match.custom_emojis
                else None,
            )
        )

    plan = build_plan(mode)
    state.steps_total = len(plan)
    if match.hidden_king_team and match.champion_first_pick:
        start = player_draft_length(mode)
        state.champion_steps = tuple(
            (step.action, state.side_of(team_for_role(step.role, match.champion_first_pick)))
            for step in plan[start:]
        )
        if match.status == Status.CHAMPION_DRAFT:
            state.champion_step = match.step_index - start
    if match.status in {Status.PLAYER_DRAFT, Status.CHAMPION_DRAFT} and match.step_index < len(
        plan
    ):
        step = plan[match.step_index]
        first = (
            match.player_first_pick if step.action == "player_pick" else match.champion_first_pick
        )
        state.step_action = step.action
        state.acting_team = team_for_role(step.role, first)
        actor = acting_line(players, state.acting_team, step.action)
        state.acting_captain_name = actor.name if actor else ""
        state.turn_position, state.turn_total = _turn_progress(plan, match.step_index)
        _next_turn(state, plan, match, players)
    if match.status == Status.CHAMPION_DRAFT:
        used = set(
            match.draft_actions.filter(target_champion__isnull=False).values_list(
                "target_champion_id", flat=True
            )
        )
        rows = Champion.objects.filter(pk__in=match.champion_pool).order_by("name")
        state.champions = [
            ChampionOption(
                row.pk,
                row.name,
                # Where the bot can't use external emojis, buttons fall back to the plain one.
                row.discord_emoji_id if match.custom_emojis else None,
                taken=row.pk in used,
                unicode_emoji=row.unicode_emoji,
            )
            for row in rows
        ]

    report = match.submissions.filter(verdict="report").select_related("captain").first()
    if report is not None:
        state.reported_winner = report.claimed_winner
        state.reported_by = report.captain.display_name
    if match.status == Status.COMPLETED:
        if interim.enabled(match.community_id):
            state.deltas = {
                pid: after - before for pid, (before, after) in interim.match_changes(match).items()
            }
        else:
            state.deltas = match_deltas(match)
    if match.status == Status.CAPTAIN_PHASE:
        active = {line.player_id for line in players}
        state.voted_ids = frozenset(
            match.captain_votes.filter(voter_id__in=active).values_list("voter_id", flat=True)
        )
        state.captain_min_games = mode.captains.min_games
        allowed = standing.eligibility(match.community, mode, active)
        state.players = [
            replace(
                line,
                captain_ok=allowed[line.player_id].eligibility.ok,
                captain_note=allowed[line.player_id].eligibility.reason,
            )
            for line in state.players
        ]
    if match.status == Status.TEAM_CONFIRM:
        state.teams_confirmed_ids = frozenset(
            participants.filter(teams_confirmed_at__isnull=False).values_list(
                "player_id", flat=True
            )
        )
    if match.status == Status.CAPTAIN_CHECKIN:
        state.keep_captains_on_timeout = runtime.of(match.community_id).keep_captains_on_timeout
        state.checked_in_ids = frozenset(
            participants.filter(is_captain=True, checked_in_at__isnull=False).values_list(
                "player_id", flat=True
            )
        )
        asking: dict[str, list[str]] = {}
        for row in match.captain_requests.filter(status="pending").select_related("requester"):
            asking.setdefault(row.team, []).append(row.requester.display_name)
        state.captain_asking = {team: tuple(names) for team, names in asking.items()}
    state.api_lobby_failed = match.api_lobby_failed
    state.api_lobby = bool(match.api_party_id)
    state.api_started = match.api_started_at is not None
    if match.api_lobby_created_at is not None:
        from league.services.draft import API_LOBBY_MINUTES

        state.api_leaves_at = match.api_lobby_created_at + timedelta(minutes=API_LOBBY_MINUTES)
    if match.status == Status.IN_PROGRESS:
        from league.services import early_leave

        state.early_leave_minutes = mode.results.early_leave_minutes
        claim = early_leave.outstanding(match)
        if claim is not None:
            state.early_leave_name = claim.leaver.display_name
            state.early_leave_by = claim.requested_by.display_name
            state.early_leave_status = claim.status
        state.early_leave_open = early_leave.can_report(match)
    state.draft_name = draft_name(match.rng_seed)
    state.gif_url = pick_gif(match.rng_seed, draft_gifs())
    state.on_hold = match.held_seconds is not None
    state.can_request_sub = match.kind == MatchKind.RANKED and match.status in SUBBABLE
    if match.kind == MatchKind.RANKED and match.status in swaps.SWAPPABLE:
        state.can_swap = True
        offer = swaps.pending(match)
        if offer is not None:
            state.swap = SwapLine(
                offer.pk,
                offer.requested_by.display_name,
                offer.give.display_name,
                offer.take.display_name,
                offer.deadline_at,
            )
    state.subs = _sub_lines(match)
    return state


def acting_line(players: list[PlayerLine], team: str, action: str) -> PlayerLine | None:
    """Who acts for `team`: the captain picks players; heroes are banned and picked by the hero
    captain, when the captain has handed the hero draft to one."""
    on_team = [p for p in players if p.team == team]
    if action != "player_pick":
        hero = next((p for p in on_team if p.is_hero_drafter), None)
        if hero is not None:
            return hero
    return next((p for p in on_team if p.is_captain), None)


def _hero_draft(state: BoardState, match: Match) -> None:
    """Mark who drafts heroes, and who has asked to, while it matters: from the coinflip to the
    end of the hero draft. Never anyone's preferences."""
    from league.services import hero_draft

    if not hero_draft.enabled(match) or match.status not in hero_draft.SHOWN:
        return
    state.hero_draft = True
    drafters = {}
    for team in ("A", "B"):
        if match.hero_captain_id(team) is not None:
            drafters[team] = match.hero_drafter_of(team).pk
    state.players = [
        replace(line, is_hero_drafter=True)
        if not line.is_captain and drafters.get(line.team) == line.player_id
        else line
        for line in state.players
    ]
    asking: dict[str, list[str]] = {}
    pending = match.hero_requests.filter(status="pending").select_related("player")
    for row in pending.order_by("created_at", "id"):
        asking.setdefault(row.team, []).append(row.player.display_name)
    state.hero_asking = {team: tuple(names) for team, names in asking.items()}


def _next_turn(
    state: BoardState, plan: tuple[PlanStep, ...], match: Match, players: list[PlayerLine]
) -> None:
    """Name who goes next, unless it's the same captain doing the same again."""
    step = plan[match.step_index]
    if match.step_index + 1 >= len(plan):
        return
    upcoming = plan[match.step_index + 1]
    if (upcoming.action == "player_pick") != (step.action == "player_pick"):
        return  # The next step belongs to the next phase.
    first = (
        match.player_first_pick if upcoming.action == "player_pick" else match.champion_first_pick
    )
    team = team_for_role(upcoming.role, first)
    if team == state.acting_team and upcoming.action == step.action:
        return
    captain = acting_line(players, team, upcoming.action)
    if captain is not None:
        state.next_captain_name = captain.name
        state.next_action = upcoming.action


def _sub_lines(match: Match) -> list[SubLine]:
    rows = (
        SubRequest.objects.filter(match=match, status__in=UNRESOLVED)
        .select_related("leaving", "requested_by")
        .order_by("id")
    )
    teams = dict(match.participants.filter(is_active=True).values_list("player_id", "team"))
    lines = []
    for row in rows:
        offer = row.offers.filter(status=OfferStatus.PENDING).select_related("player").first()
        lines.append(
            SubLine(
                id=row.pk,
                status=row.status,
                leaving_name=row.leaving.display_name,
                team=teams.get(row.leaving_id, ""),
                requested_by_name=row.requested_by.display_name if row.requested_by else "",
                is_self=row.is_self,
                deadline_at=row.deadline_at,
                name_until=row.name_until,
                offer_name=offer.player.display_name if offer else "",
                offer_from_queue=bool(offer and offer.source == OfferSource.QUEUE),
                offer_from_prio=bool(offer and offer.source == OfferSource.PRIO),
                offer_deadline_at=offer.deadline_at if offer else None,
                reason=row.reason,
            )
        )
    return lines


@dataclass(frozen=True, slots=True)
class QueueView:
    size: int
    capacity: int
    players: list[str]
    mode_name: str
    live_matches: int
    waiting_room_channel_id: int | None = None


def queue_view(community: Community) -> QueueView:
    mode = parse_mode(community.active_mode.body)
    entries = QueueEntry.objects.filter(community=community).select_related("player")
    return QueueView(
        size=entries.count(),
        capacity=mode.lobby_size,
        players=[entry.player.display_name for entry in entries],
        mode_name=mode.name,
        live_matches=Match.objects.filter(community=community, kind=MatchKind.RANKED)
        .exclude(status__in=TERMINAL)
        .count(),
        waiting_room_channel_id=community.waiting_room_channel_id,
    )


@dataclass(frozen=True, slots=True)
class ResultRow:
    player_id: int
    discord_user_id: int
    name: str
    before: int
    after: int
    is_captain: bool
    award: str = ""  # "mvp", "key" or empty.
    stat_line: str = ""  # "Mirage 12/8/13, 38k damage", from the scoreboard read.

    @property
    def delta(self) -> int:
        return self.after - self.before


@dataclass(slots=True)
class ResultsView:
    match_id: int
    winner: str
    hidden_king_team: str
    expected_a: float
    delta_a: int
    avg_a: float
    avg_b: float
    team_a: list[ResultRow]
    team_b: list[ResultRow]
    champions_a: list[str]
    champions_b: list[str]
    bans: list[str]
    screenshot: ResultSubmission | None
    captains: dict[str, str] = field(default_factory=dict)
    duration_s: int | None = None
    deadlock_match_id: int | None = None

    def team_name(self, team: str) -> str:
        return team_name(self.captains.get(team, "Captain"))


def _compact(value: int | None) -> str:
    if value is None:
        return "?"
    if value >= 10_000:
        return f"{value // 1000}k"
    if value >= 1000:
        return f"{value / 1000:.1f}k"
    return str(value)


def stat_line(stat: PlayerMatchStat) -> str:
    kda = f"{stat.kills if stat.kills is not None else '?'}/" + (
        f"{stat.deaths if stat.deaths is not None else '?'}/"
        f"{stat.assists if stat.assists is not None else '?'}"
    )
    hero = stat.hero.name if stat.hero else stat.hero_name
    return f"{hero} {kda}, {_compact(stat.player_damage)} damage".strip()


def results_view(match_id: int) -> ResultsView:
    match = Match.objects.select_related("season").get(pk=match_id)
    events = {
        event.player_id: event
        for event in RatingEvent.objects.filter(match=match, run__kind="live").select_related("run")
    }
    team_a: list[ResultRow] = []
    team_b: list[ResultRow] = []
    net = match_deltas(match)  # Live plus any corrections, such as awards that came later.
    awards = award_service.current(match)[0]
    read = ocr.latest_read(match)
    stats = {
        stat.player_id: stat
        for stat in (read.stats.select_related("hero") if read else [])
        if stat.player_id is not None
    }
    from league.services import api_results  # Imports boards' helpers, so not at the top.

    api_lines = api_results.api_stat_lines(match)
    api_check = api_results.latest_ok(match)
    participants = match.participants.filter(removed_reason="").select_related("player")
    points = interim.match_changes(match) if interim.enabled(match.community_id) else None
    for participant in participants:
        event = events.get(participant.player_id)
        live_after = event.rating_after if event else match.season.start_rating
        before = live_after - event.delta if event else live_after
        after = before + net.get(participant.player_id, 0) if event else live_after
        if points is not None:
            before, after = points.get(participant.player_id, (before, after))
        stat = stats.get(participant.player_id)
        row = ResultRow(
            player_id=participant.player_id,
            discord_user_id=participant.player.discord_user_id,
            name=participant.player.display_name,
            before=before,
            after=after,
            is_captain=participant.is_captain,
            award=awards.get(participant.player_id, ""),
            stat_line=stat_line(stat) if stat else api_lines.get(participant.player_id, ""),
        )
        (team_a if participant.team == "A" else team_b).append(row)
    team_a.sort(key=lambda r: -r.before)
    team_b.sort(key=lambda r: -r.before)

    sample_a = next((events[r.player_id] for r in team_a if r.player_id in events), None)
    delta_a = sample_a.delta if sample_a else 0
    expected_a = sample_a.expected if sample_a and sample_a.expected else 0.5
    avg_a = sample_a.team_avg if sample_a and sample_a.team_avg else 0.0
    avg_b = sample_a.opp_avg if sample_a and sample_a.opp_avg else 0.0
    if points is not None and team_a and team_b:
        # The interim's own numbers: points before the match, and Elo's chance from them.
        delta_a = team_a[0].delta
        avg_a = sum(row.before for row in team_a) / len(team_a)
        avg_b = sum(row.before for row in team_b) / len(team_b)
        expected_a = interim.expected(avg_a, avg_b)
    names = dict(Champion.objects.values_list("pk", "name"))
    champions: dict[str, list[str]] = {"A": [], "B": []}
    bans: list[str] = []
    for action in match.draft_actions.filter(target_champion__isnull=False).order_by("step_index"):
        champion_id = action.target_champion_id
        if champion_id is None:
            continue
        name = names.get(champion_id, str(champion_id))
        if action.action == "pick":
            champions[action.team].append(name)
        elif action.action == "ban":
            bans.append(name)
    screenshot = match.submissions.filter(archive_message_id__isnull=False).order_by("id").first()
    return ResultsView(
        match_id=match.pk,
        winner=match.winner,
        hidden_king_team=match.hidden_king_team,
        expected_a=expected_a,
        delta_a=delta_a,
        avg_a=avg_a,
        avg_b=avg_b,
        team_a=team_a,
        team_b=team_b,
        champions_a=champions["A"],
        champions_b=champions["B"],
        bans=bans,
        screenshot=screenshot,
        captains=captain_names(match),
        duration_s=(read.duration_s if read else None)
        or (api_check.duration_s if api_check else None),
        deadlock_match_id=match.deadlock_match_id
        or next(
            (
                sub.deadlock_match_id
                for sub in match.submissions.order_by("id")
                if sub.deadlock_match_id
            ),
            None,
        ),
    )


@dataclass(frozen=True, slots=True)
class CorrectionLine:
    discord_user_id: int
    name: str
    net: int
    rating: int


@dataclass(frozen=True, slots=True)
class CorrectionView:
    match_id: int
    summary: str
    reason: str
    lines: list[CorrectionLine]
    more: int


def correction_view(
    match_id: int, run_id: int | None, outcome: str, reason: str, limit: int = 20
) -> CorrectionView:
    """Net rating changes from one correction, across every match it touched."""
    match = Match.objects.get(pk=match_id)
    if outcome in {"A", "B"}:
        summary = f"{outcome_label(match, outcome)} won"
    else:
        summary = {"void": "voided", "sub": "roster changed"}.get(outcome, "updated")
    lines: list[CorrectionLine] = []
    more = 0
    if run_id is not None:
        net: dict[tuple[int, str], int] = {}
        events = RatingEvent.objects.filter(run_id=run_id).select_related("player")
        latest: dict[tuple[int, str], int] = {}
        for event in events.order_by("id"):
            key = (event.player.discord_user_id, event.player.display_name)
            net[key] = net.get(key, 0) + event.delta
            latest[key] = event.rating_after
        ordered = sorted(
            (
                CorrectionLine(uid, name, total, latest[(uid, name)])
                for (uid, name), total in net.items()
                if total
            ),
            key=lambda line: -abs(line.net),
        )
        lines = ordered[:limit]
        more = max(0, len(ordered) - limit)
    return CorrectionView(match_id, summary, reason, lines, more)


@dataclass(slots=True)
class PlayerStats:
    name: str
    rating: int
    games: int
    wins: int
    losses: int
    rank: int | None  # Their place on the #leaderboard, which lists everyone with a record.
    recent: list[tuple[int, int, int]]  # (match ID, delta, rating after)
    ranked: int = 0  # How many players the leaderboard lists.
    season: str = ""
    rating_label: str = "Rating"
    tier: str = ""  # OpenSkill seasons only.
    placement: str = ""
    mu: float | None = None
    sigma: float | None = None
    mvps: int = 0
    keys: int = 0
    scoreboards: int = 0  # Matches with a scoreboard row for this player.
    avg_kda: tuple[float, float, float] | None = None
    avg_damage: float | None = None
    strikes: str = ""
    captain: str = ""


def _scoreboard_averages(
    player: Player,
) -> tuple[int, tuple[float, float, float] | None, float | None]:
    """Across the latest read of each match this player was matched in."""
    latest: dict[int, PlayerMatchStat] = {}
    for stat in PlayerMatchStat.objects.filter(player=player).order_by("match_id", "read_id"):
        latest[stat.match_id] = stat
    rows = list(latest.values())
    if not rows:
        return 0, None, None

    def mean(values: list[int | None]) -> float | None:
        known = [v for v in values if v is not None]
        return sum(known) / len(known) if known else None

    k, d, a = (mean([getattr(r, f) for r in rows]) for f in ("kills", "deaths", "assists"))
    kda = (k, d, a) if None not in (k, d, a) else None
    return len(rows), kda, mean([r.player_damage for r in rows])  # type: ignore[return-value]


def player_stats(season: Season, player: Player, history: int = 10) -> PlayerStats:
    row = PlayerRating.objects.filter(season=season, player=player).first()
    rating = row.rating if row else season.start_rating
    games = row.games if row else 0
    # The same place the #leaderboard shows, so the two never disagree.
    line, ranked = leaderboards.player_row(season, player)
    rank = line.rank if line else None
    recent = RatingEvent.objects.filter(season=season, player=player).order_by("-id")[:history]
    stats = PlayerStats(
        name=player.display_name,
        rating=rating,
        games=games,
        wins=row.wins if row else 0,
        losses=row.losses if row else 0,
        rank=rank,
        ranked=ranked,
        recent=[(event.match_id or 0, event.delta, event.rating_after) for event in recent],
        season=season.name,
        rating_label=leaderboards.label(season.community_id),
    )
    from league.domain.openskill_v1 import tier

    state = ratings.state_of(season, row)
    stats.tier = tier(state.mu, state.sigma, ratings.params_for(season))
    stats.mu, stats.sigma = float(state.mu), float(state.sigma)
    stats.placement = ratings.placement_labels(season, [player.pk]).get(player.pk, "")
    if interim.enabled(season.community_id):
        # The interim shows NeatQueue's points and record: OpenSkill's tier and placement
        # describe a rating players don't see yet.
        record = leaderboards.shown(season, [player.pk])[player.pk]
        stats.rating, stats.wins, stats.losses = record.rating, record.wins, record.losses
        stats.games = record.games
        stats.recent = interim.recent(season, player, history)
        stats.tier = ""
        stats.placement = ""
    award_rows = MatchAward.objects.filter(player=player, match__season=season)
    current: dict[int, dict[int, str]] = {}
    for match_id, revision, kind in award_rows.values_list("match_id", "revision", "kind"):
        current.setdefault(match_id, {})[revision] = kind
    latest_revisions = dict(
        MatchAward.objects.filter(match_id__in=list(current))
        .values("match_id")
        .annotate(top=Max("revision"))
        .values_list("match_id", "top")
    )
    for match_id, kinds in current.items():
        latest_kind = kinds.get(latest_revisions.get(match_id, -1))
        stats.mvps += latest_kind == "mvp"
        stats.keys += latest_kind == "key"
    stats.scoreboards, stats.avg_kda, stats.avg_damage = _scoreboard_averages(player)
    community = season.community
    now_standing = standing.standing(community, player)
    stats.strikes = standing.describe(now_standing, standing.strike_policy(community))
    mode = parse_mode(community.active_mode.body)
    eligible = standing.eligibility(community, mode, [player.pk])[player.pk].eligibility
    if eligible.ok:
        stats.captain = "can captain"
    elif eligible.reason == "barred by staff":
        stats.captain = "barred from captaining by staff"
    else:
        stats.captain = f"can't captain yet ({eligible.reason})"
    return stats
