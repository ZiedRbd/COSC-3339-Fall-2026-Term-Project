"""Who is on call, checking a schedule, and handing tickets to people."""
from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from .json_settings import SETTINGS
from .models import EscalationTier, Incident, Shift, Team, TeamMember, User
from .notifications import notify
from .timeline import log_event

# How many unfinished tickets one solver may hold at a time
MAX_ACTIVE_TICKETS = SETTINGS["tickets"]["max_tickets_a_solver_can_hold"]

# Every tier's wait is multiplied by the factor of the ticket's severity,
# so a factor below 1 escalates sooner and one above 1 later
SEVERITY_FACTOR = SETTINGS["tickets"]["escalation_wait_multiplier_by_severity"]


def who_is_on_call(team: Team, at: datetime | None = None, on_call_role: str = "primary") -> User | None:
    """
    The person on call for a team at a given moment, or None if nobody is.
    A shift runs from starts_at up to ends_at, and the ends_at moment
    itself already belongs to the next shift, so a ticket filed at
    exactly 16:00 goes to whoever starts at 16:00. Anyone who is
    deactivated, is not a solver, or is no longer on the team is skipped
    even if a shift names them. Primary by default; ask for the secondary
    with on_call_role="secondary".
    """
    if at is None:
        at = timezone.now()
    shift = (
        Shift.objects.filter(
            team=team,
            on_call_role=on_call_role,
            starts_at__lte=at,
            ends_at__gt=at,
            solver__is_active=True,
            solver__role="solver",
            solver__teammember__team=team,
        )
        .select_related("solver")
        .order_by("starts_at", "id")
        .first()
    )
    if shift is None:
        return None
    return shift.solver


def who_is_secondary_on_call(team: Team, at: datetime | None = None) -> User | None:
    """The backup solver for a team at a given moment, or None."""
    return who_is_on_call(team, at, on_call_role="secondary")


def on_call_solvers(team: Team, at: datetime | None = None) -> list[User]:
    """Everyone on call right now, primary first, then secondary. Empty slots skipped."""
    return [solver for solver in (who_is_on_call(team, at), who_is_secondary_on_call(team, at)) if solver is not None]


def active_ticket_count(solver: User) -> int:
    """How many unfinished tickets this solver holds. Resolved and Closed do not count."""
    return Incident.objects.filter(
        assigned_to=solver, status__in=("assigned", "in_progress"), is_deleted=False,
    ).count()


def pick_solver(team: Team, at: datetime | None = None) -> User | None:
    """
    Who takes the next ticket: the primary while they hold fewer than
    MAX_ACTIVE_TICKETS, then the secondary while they do, otherwise None.
    """
    for solver in on_call_solvers(team, at):
        if active_ticket_count(solver) < MAX_ACTIVE_TICKETS:
            return solver
    return None


def on_call_roster(team: Team, window_start: datetime, window_end: datetime,
                   on_call_role: str | None = "primary") -> QuerySet[Shift]:
    """
    All shifts for a team that fall inside a time window, for example one
    week of the calendar. A shift counts if any part of it is inside the
    window, so a shift that starts before the window but ends inside it
    is included. The list is sorted by start time, so the first item is
    the shift that starts soonest. Primary shifts by default; pass
    on_call_role=None for both roles.
    """
    shifts = Shift.objects.filter(team=team, starts_at__lt=window_end, ends_at__gt=window_start)
    if on_call_role:
        shifts = shifts.filter(on_call_role=on_call_role)
    return shifts.select_related("solver").order_by("starts_at", "id")


def team_for(incident: Incident) -> Team | None:
    """
    The team a ticket goes to: the one that owns its service, or, when
    that team was removed or the service has none, the one the ticket is
    already with. None when neither is there, and then nobody can be
    given the ticket.
    """
    for team in (incident.service.owning_team, incident.assigned_team):
        if team is not None and team.is_active:
            return team
    return None


def release_to_queue(incident: Incident) -> None:
    """
    The ticket has no solver any more: it is Open again, at the start of
    its team's policy, and waits in the queue. Saves the ticket. Does not
    write the timeline; the caller says why it happened.
    """
    incident.assigned_to = None
    incident.status = "open"
    incident.escalation_level = 0
    incident.escalation_timer_started_at = None
    incident.is_unassigned_after_escalation = False
    incident.save()


def assign_now(incident: Incident, by: User, at: datetime | None = None) -> User | None:
    """
    Hand an unassigned ticket to whoever is on call for the team it goes
    to and still has room, and write what happened to the timeline either
    way. Used when a ticket is filed, reopened, or sent back to the queue
    by an override. The ticket stays Open and unassigned when no team
    handles its service, nobody is on call, or everyone on call already
    holds MAX_ACTIVE_TICKETS. Returns the solver it went to, or None.
    """
    team = team_for(incident)
    if team is None:
        log_event(incident, by, "assignment_failed",
                  f"Nobody is on call for {incident.service.name} right now, so this ticket is waiting to be assigned")
        return None
    with transaction.atomic():
        _one_at_a_time(team)
        # While this request waited its turn, another one may already have
        # handed this ticket out. Read it again and leave it alone if so.
        incident.refresh_from_db()
        if incident.assigned_to_id is not None:
            return incident.assigned_to
        incident.assigned_team = team
        # Anything already waiting is older and goes first, in case a slot
        # opened that nothing has handed out yet
        assign_waiting(team, skip=incident)
        solver = pick_solver(team, at)
        if solver is None:
            incident.save()
            if on_call_solvers(team, at):
                log_event(incident, by, "assignment_failed",
                          f"Everyone on call for {team.name} is full, so this ticket is waiting in the queue")
                _notify_about_queue(team, incident,
                                    f"everyone on call for {team.name} holds {_tickets(MAX_ACTIVE_TICKETS)}")
            else:
                log_event(incident, by, "assignment_failed",
                          f"Nobody is on call for {team.name} right now, so this ticket is waiting to be assigned")
            return None
        _hand_to(incident, solver, by, "assignment", f"Assigned to {_full_name(solver)}, on call for {team.name}",
                 "assigned", "was assigned to you", at)
        return solver


def _one_at_a_time(team: Team) -> None:
    """
    Only one request at a time hands out a team's tickets. Locks the
    team's row until the surrounding transaction ends, so a second request
    waits here and then reads what the first one did. Without it two
    requests can both see the same ticket waiting and both assign it.
    no_key leaves the row free for new tickets and shifts to point at.
    """
    Team.objects.select_for_update(no_key=True).get(pk=team.pk)


def _start_clock(incident: Incident, at: datetime | None = None, level: int = 0) -> None:
    """
    The ticket has a new owner: the escalation stopwatch starts from zero.
    A fresh assignment, a reassignment and a reopen start at tier 1,
    which is level 0; an escalation passes the level it moved to. Does
    not save.
    """
    incident.escalation_timer_started_at = at or timezone.now()
    incident.escalation_level = level
    incident.is_unassigned_after_escalation = False


def _ticket_label(incident: Incident) -> str:
    """How a notification names a ticket: its number, service and severity."""
    return f"Ticket #{incident.pk} for {incident.service.name}, {incident.priority} severity,"


# What every assignment notification asks the solver to do
TAKE_IT = "Open it and move it to In Progress to take responsibility, or it escalates"


def _hand_to(incident: Incident, solver: User, by: User | None, update_type: str, body: str, event: str,
             happened: str, at: datetime | None = None, level: int = 0, tier: int | None = None) -> None:
    """
    The one place a ticket gets an owner. Sets the solver, starts the
    escalation clock, saves, writes the timeline entry and notifies the
    solver with the ticket number, service, severity and what to do next.
    An escalation passes `tier`, the number of the tier it moved to.
    """
    old_holder = incident.assigned_to
    incident.assigned_to = solver
    if incident.status == "open":
        incident.status = "assigned"
    _start_clock(incident, at, level)
    incident.save()
    log_event(incident, by or solver, update_type, body, old_assignee=old_holder, new_assignee=solver,
              escalated_to_tier=tier)
    action = TAKE_IT if incident.status == "assigned" else "It is already In Progress, so carry on with the work"
    notify(solver, incident, event, f"{_ticket_label(incident)} {happened}. {action}.")


def _waiting(team: Team) -> QuerySet[Incident]:
    """A team's Open tickets that nobody holds and that can be handed out, oldest first."""
    return Incident.objects.filter(
        assigned_team=team, status="open", assigned_to__isnull=True, is_deleted=False,
        is_unassigned_after_escalation=False,
    ).order_by("created_at", "id")


def _admins() -> list[User]:
    """Every active administrator."""
    return list(User.objects.filter(is_superuser=True, is_active=True))


def _lead_or_admins(team: Team) -> list[User]:
    """The team's lead, or the administrators when the team has no active lead."""
    if team.lead is not None and team.lead.is_active:
        return [team.lead]
    return _admins()


def _notify_about_queue(team: Team, incident: Incident, why: str) -> None:
    """
    A ticket just started waiting. The lead hears about the first one
    waiting; the administrators hear about the second and each one after
    it. A team with no lead tells the administrators, and a site with no
    administrator tells the lead, so a waiting ticket is never silent.
    Tickets escalated to administration are not part of the queue.
    """
    waiting = _waiting(team).count()
    if waiting < SETTINGS["tickets"]["waiting_ticket_number_that_notifies_the_administrator"]:
        # Few enough waiting that the lead handles it, and the message needs no count
        people_to_tell, how_many_wait = _lead_or_admins(team), ""
    else:
        # The queue is growing: the administrators are told, with how many tickets wait
        people_to_tell = _admins() or _lead_or_admins(team)
        how_many_wait = f" {_tickets(waiting)} {'is' if waiting == 1 else 'are'} waiting for {team.name}."
    for person in people_to_tell:
        notify(person, incident, "queued",
               f"{_ticket_label(incident)} is waiting because {why}.{how_many_wait} "
               f"It is assigned as soon as a solver on call has room.")


def assign_on_creation(incident: Incident) -> User | None:
    """A brand new ticket. The reporter filing it is recorded as the author."""
    return assign_now(incident, incident.reported_by, incident.created_at)


def assign_waiting(team: Team, by: User | None = None, skip: Incident | None = None) -> int:
    """
    Every waiting ticket of this team gets another chance at the solvers
    on call right now. Runs every minute from the escalate command, and
    straight away whenever a slot may have opened: a ticket is resolved,
    closed, deleted or reassigned, a schedule changes, or a solver opens
    the list. Oldest ticket first, each one to whoever on call has room,
    stopping when nobody does. Quiet when it cannot assign: the ticket
    already says it is waiting. Pass the lead whose schedule change set
    this off as `by`; with nobody, the timeline says it was automatic.
    `skip` leaves one ticket out, for the caller that is assigning it
    itself. Returns how many tickets were assigned.
    """
    how = "Assigned" if by else "Assigned automatically"
    waiting = _waiting(team).exclude(pk=skip.pk) if skip is not None else _waiting(team)
    # Nothing waiting is the usual case, and it needs no lock
    if not waiting.exists():
        return 0
    count = 0
    with transaction.atomic():
        _one_at_a_time(team)
        # Read after the lock, so a ticket another request just handed out
        # is no longer in the list. A ticket someone is editing or deleting
        # right now is left for the next pass.
        for incident in waiting.select_for_update(of=("self",), skip_locked=True):
            solver = pick_solver(team)
            if solver is None:
                break
            _hand_to(incident, solver, by, "assignment", f"{how} to {_full_name(solver)}, on call for {team.name}",
                     "assigned", "was assigned to you")
            count += 1
    return count


def assign_all_waiting() -> int:
    """Every team with a waiting ticket gets its queue handed out. Returns how many were assigned."""
    waiting_teams = Incident.objects.filter(
        status="open", assigned_to__isnull=True, is_deleted=False, is_unassigned_after_escalation=False,
        assigned_team__isnull=False,
    ).values("assigned_team_id")
    return sum(assign_waiting(team) for team in Team.objects.filter(id__in=waiting_teams, is_active=True))


def is_lead(user: User, team: Team) -> bool:
    """True when this user leads this team. One comparison, no query."""
    return team.lead_id == user.id


def _full_name(user: User) -> str:
    """A person's first and last name, or their email when they have no name."""
    return f"{user.first_name} {user.last_name}".strip() or user.email


def _clock(moment: datetime) -> str:
    """The time of day in Chicago time, written like 9:05."""
    moment = timezone.localtime(moment)
    return f"{moment.hour}:{moment.minute:02d}"


def _window(start: datetime, end: datetime) -> str:
    """A stretch of time in words, Chicago time: "Monday from 9:00 to 10:30"."""
    start_local, end_local = timezone.localtime(start), timezone.localtime(end)
    if start_local.date() == end_local.date():
        return f"{start_local:%A} from {_clock(start)} to {_clock(end)}"
    return f"{start_local:%A} {_clock(start)} to {end_local:%A} {_clock(end)}"


def _problem(what: str, start: datetime, end: datetime, from_now: bool = False) -> str:
    """
    An error naming the day and the window, the way the spec asks:
    "Wednesday is missing coverage from 9:00 to 10:30", or across midnight
    "Missing coverage from Wednesday 22:00 to Thursday 6:00". A window that
    opens at this very moment says "from now (22:11)" so nobody thinks the
    check looked into the past.
    """
    start_local, end_local = timezone.localtime(start), timezone.localtime(end)
    if start_local.date() == end_local.date():
        opens = f"now, {_clock(start)}," if from_now else _clock(start)
        return f"{start_local:%A} is {what} from {opens} to {_clock(end)}"
    opens = f"now, {start_local:%A} {_clock(start)}," if from_now else f"{start_local:%A} {_clock(start)}"
    return f"{what.capitalize()} from {opens} to {end_local:%A} {_clock(end)}"


SCHEDULE = SETTINGS["on_call_schedule"]
MAX_SHIFT = timedelta(hours=SCHEDULE["primary_shift_max_hours"])
MAX_SECONDARY_SHIFT = timedelta(hours=SCHEDULE["secondary_shift_max_hours"])
SECONDARY_BREAK = timedelta(hours=SCHEDULE["rest_hours_between_secondary_shifts"])


def _whole_hours(duration: timedelta) -> int:
    """How many full hours a stretch of time holds."""
    return int(duration.total_seconds() // 3600)


def _hours(duration: timedelta) -> str:
    """ "1 hour", "12 hours". """
    count = _whole_hours(duration)
    return f"{count} hour{'' if count == 1 else 's'}"


def _tickets(count: int) -> str:
    """ "1 ticket", "3 tickets". """
    return f"{count} ticket{'' if count == 1 else 's'}"


def _solver_problems(shift: Shift, team: Team) -> list[str]:
    """Why this person cannot take a shift on this team at all, as a list."""
    errors = []
    if not shift.solver.is_active:
        errors.append(f"{_full_name(shift.solver)} was removed and cannot take a shift")
    if shift.solver.role != "solver":
        errors.append(f"{_full_name(shift.solver)} is a reporter and cannot take a shift")
    if not TeamMember.objects.filter(user=shift.solver, team=team).exists():
        errors.append(f"{_full_name(shift.solver)} is not on {team.name}")
    return errors


def _already_on_call(clash: Shift) -> str:
    """The sentence for a person who is on call somewhere else in the same hours."""
    role = "secondary on call" if clash.on_call_role == "secondary" else "on call"
    return (f"{_full_name(clash.solver)} is already {role} for {clash.team.name} "
            f"{_window(clash.starts_at, clash.ends_at)}")


def validate_schedule(team: Team, proposed: Iterable[Shift], now: datetime | None = None) -> list[str]:
    """
    Check a team's whole future primary schedule and return the list of
    problems, empty when it is fine. Shifts that already ended are
    ignored. Cover must run from now to the last shift with no gap and no
    overlap, one person may not be on call twice at once (another team,
    or secondary on this one), and only solvers who are on the team may
    take a shift. A shift is at most 12 hours and nobody takes two shifts
    in a row.
    """
    if now is None:
        now = timezone.now()
    errors = []
    for shift in proposed:
        if shift.ends_at <= shift.starts_at:
            errors.append(f"Shift on {timezone.localtime(shift.starts_at):%A} ends before it starts")
    # Inverted shifts are reported above and kept out of the other checks.
    # Shifts that already ended are history and kept out too.
    shifts = sorted([shift for shift in proposed if shift.ends_at > shift.starts_at and shift.ends_at > now],
                    key=lambda shift: shift.starts_at)

    for shift in shifts:
        if shift.ends_at - shift.starts_at > MAX_SHIFT:
            errors.append(f"{_full_name(shift.solver)}'s shift on {timezone.localtime(shift.starts_at):%A} "
                          f"is longer than {_hours(MAX_SHIFT)}")
        errors += _solver_problems(shift, team)
        # This team's other primary shifts are checked by the walk below
        clash = (
            # A removed team keeps its old shifts as history; they hold nobody back
            Shift.objects.filter(solver=shift.solver, starts_at__lt=shift.ends_at, ends_at__gt=shift.starts_at,
                                 team__is_active=True)
            .exclude(team=team, on_call_role="primary")
            .exclude(id=shift.id)
            .select_related("team", "solver")
            .first()
        )
        if clash:
            errors.append(_already_on_call(clash))

    # Nobody works two shifts in a row: the person who just finished cannot
    # be the one who starts the next shift on the same team.
    for before, after in zip(shifts, shifts[1:]):
        if before.solver_id == after.solver_id and after.starts_at == before.ends_at:
            errors.append(f"{_full_name(after.solver)} cannot take two shifts in a row on {team.name}: "
                          f"{_window(before.starts_at, after.ends_at)}")

    # Walk forward from now. Each shift should start exactly where the
    # cursor stands: later is a gap, earlier is a double booking. A shift
    # that is running right now started before now, which is fine.
    cursor = now
    for shift in shifts:
        start = max(shift.starts_at, now)
        if start > cursor:
            errors.append(_problem("missing coverage", cursor, start, from_now=cursor == now))
        elif start < cursor:
            errors.append(_problem("double booked", start, min(cursor, shift.ends_at)))
        cursor = max(cursor, shift.ends_at)
    return errors


def validate_secondary(team: Team, proposed: Iterable[Shift], now: datetime | None = None) -> list[str]:
    """
    Check a team's future secondary shifts and return the list of
    problems, empty when it is fine. A secondary is optional, so hours
    with nobody are fine. A secondary shift is at most 24 hours, a team
    has one secondary at a time, nobody is on call twice at once in any
    role on any team, and a person rests 24 hours between their secondary
    shifts.
    """
    if now is None:
        now = timezone.now()
    errors = []
    shifts = sorted([shift for shift in proposed if shift.ends_at > shift.starts_at and shift.ends_at > now],
                    key=lambda shift: shift.starts_at)
    saved_ids = [shift.id for shift in proposed if shift.id]

    for shift in shifts:
        name = _full_name(shift.solver)
        if shift.ends_at - shift.starts_at > MAX_SECONDARY_SHIFT:
            errors.append(f"{name}'s secondary shift on {timezone.localtime(shift.starts_at):%A} "
                          f"is longer than {_hours(MAX_SECONDARY_SHIFT)}")
        errors += _solver_problems(shift, team)
        # Everything this person already has that is not one of the shifts being checked
        elsewhere = (Shift.objects.filter(solver=shift.solver, team__is_active=True)
                     .exclude(id__in=saved_ids).select_related("team", "solver"))
        clash = elsewhere.filter(starts_at__lt=shift.ends_at, ends_at__gt=shift.starts_at).first()
        if clash:
            errors.append(_already_on_call(clash))
        # Rest between this person's secondary shifts, on any team
        others = [other for other in shifts if other is not shift and other.solver_id == shift.solver_id]
        others += list(elsewhere.filter(on_call_role="secondary"))
        for other in others:
            # The two shifts in time order, so the rest is what lies between the end of one and the start of the next
            first, second = sorted((shift, other), key=lambda either: either.starts_at)
            rest = second.starts_at - first.ends_at
            if timedelta(0) <= rest < SECONDARY_BREAK:
                errors.append(f"{name} needs a {_whole_hours(SECONDARY_BREAK)} hour break between secondary shifts: "
                              f"one ends "
                              f"{timezone.localtime(first.ends_at):%A %H:%M} and the next starts "
                              f"{timezone.localtime(second.starts_at):%A %H:%M}")

    # One secondary at a time on a team
    for before, after in zip(shifts, shifts[1:]):
        if after.starts_at < before.ends_at:
            errors.append(_problem("double booked for the secondary", after.starts_at,
                                   min(before.ends_at, after.ends_at)))
    # A pair of shifts is seen from both sides, so say each thing once
    return list(dict.fromkeys(errors))


def reassign(incident: Incident, new_solver: User | None, by: User) -> str | None:
    """
    A team lead hands an active ticket to the primary or secondary solver
    on call for its team right now, and to nobody else, and only while
    that solver holds fewer than MAX_ACTIVE_TICKETS. Returns the reason it
    was refused, or None when it worked. Writes a reassignment entry
    naming the old and the new solver.
    """
    team = incident.assigned_team
    if team is None:
        return "No team handles this ticket's service, so nobody can be assigned"
    if not is_lead(by, team):
        return f"Only the lead of {team.name} can reassign its tickets"
    if incident.status in ("resolved", "closed"):
        return "Only active tickets can be reassigned"
    if new_solver is None:
        return f"Nobody is on call for {team.name} right now"
    if new_solver not in on_call_solvers(team):
        return f"{_full_name(new_solver)} is not on call for {team.name} right now"
    old_holder = incident.assigned_to
    if old_holder == new_solver:
        return f"{_full_name(new_solver)} already has this ticket"
    held = active_ticket_count(new_solver)
    if held >= MAX_ACTIVE_TICKETS:
        return f"{_full_name(new_solver)} already holds {_tickets(held)}"
    _hand_to(incident, new_solver, by, "reassignment",
             f"Reassigned from {_full_name(old_holder) if old_holder else 'nobody'} to {_full_name(new_solver)}",
             "assigned", "was reassigned to you")
    # The solver who let go may now have room for a ticket that was waiting, on any team they cover
    assign_all_waiting()
    return None


def take_over(incident: Incident, solver: User) -> str | None:
    """
    A solver on the ticket's team takes a ticket whose escalation ran
    out and that nobody holds. Before this only the team lead could hand
    such a ticket out. The solver needs room for it: somebody already
    holding MAX_ACTIVE_TICKETS is refused. Returns the reason it was
    refused, or None when it worked.
    """
    team = incident.assigned_team
    if incident.status != "open" or incident.assigned_to_id is not None or not incident.is_unassigned_after_escalation:
        return "Only a ticket that nobody holds after its escalation ran out can be taken"
    if team is None:
        return "No team handles this ticket, so nobody can take it"
    on_the_team = is_lead(solver, team) or TeamMember.objects.filter(user=solver, team=team).exists()
    if solver.role != "solver" or not solver.is_active or not on_the_team:
        return f"Only a solver on {team.name} can take this ticket"
    held = active_ticket_count(solver)
    if held >= MAX_ACTIVE_TICKETS:
        return f"You already hold {_tickets(held)}, which is the most a solver can hold"
    incident.is_unassigned_after_escalation = False
    _hand_to(incident, solver, solver, "reassignment",
             f"{_full_name(solver)} took this ticket after its escalation ran out",
             "assigned", "is yours now, because you took it")
    return None


def ensure_policy(team: Team) -> None:
    """
    Every team has a policy. A team that has none gets the default one:
    the on-call solver, then the lead, each with the wait set in
    config/settings.json. An
    Administration row on its own is not a policy, since nobody waits at
    it: it is moved after the two default tiers.
    """
    if not team.escalation_tiers.exclude(escalate_to="administration").exists():
        team.escalation_tiers.filter(escalate_to="administration").update(tier_number=3)
        EscalationTier.objects.bulk_create([
            EscalationTier(team=team, tier_number=1, escalate_to="on_call",
                           wait_minutes=SETTINGS["escalation_policy"]["new_team_minutes_for_the_on_call_solver"]),
            EscalationTier(team=team, tier_number=2, escalate_to="lead",
                           wait_minutes=SETTINGS["escalation_policy"]["new_team_minutes_for_the_team_lead"]),
        ])


def escalate_due(now: datetime | None = None) -> int:
    """
    Runs once a minute. Looks at every Assigned ticket, works out how long
    it may wait at its current tier, and moves the ones that waited too
    long. Each ticket is read again and locked just before it is judged,
    so a solver who starts work while the job runs keeps the ticket.
    Returns how many moved.
    """
    now = now or timezone.now()
    moved = 0
    due = Incident.objects.filter(status="assigned", is_deleted=False, assigned_team__isnull=False)
    for pk in list(due.values_list("pk", flat=True)):
        with transaction.atomic():
            incident = (
                Incident.objects.select_for_update(of=("self",))
                .select_related("assigned_team", "assigned_to", "service")
                .filter(pk=pk, status="assigned", is_deleted=False, assigned_team__isnull=False)
                .first()
            )
            if incident is not None and _escalate_if_overdue(incident, now):
                moved += 1
    return moved


def _minutes(amount: float) -> str:
    """A wait in words: 7.5 is "7.5 minutes", 5.0 is "5 minutes", 1 is "1 minute"."""
    return f"{amount:g} minute{'' if amount == 1 else 's'}"


def _escalate_if_overdue(incident: Incident, now: datetime) -> bool:
    """Move one Assigned ticket up if it has waited out its tier. True when it moved."""
    if incident.escalation_timer_started_at is None:
        # Assigned before the clock existed, so its wait starts now
        incident.escalation_timer_started_at = now
        incident.save(update_fields=["escalation_timer_started_at"])
        return False
    ensure_policy(incident.assigned_team)
    all_tiers = list(incident.assigned_team.escalation_tiers.select_related("escalate_to_user").order_by("tier_number"))
    # Administration is not a tier anyone waits at. It only says how the policy ends.
    tiers = [tier for tier in all_tiers if tier.escalate_to != "administration"]
    to_administration = len(tiers) < len(all_tiers)
    # escalation_level counts the tiers the ticket has left behind, so it is
    # the position of the tier it sits at. If the lead has shortened the
    # policy since, a ticket that was further along sits at the last tier.
    position = min(incident.escalation_level, len(tiers) - 1)
    minutes = tiers[position].wait_minutes * SEVERITY_FACTOR.get(incident.priority, 1)
    if now - incident.escalation_timer_started_at < timedelta(minutes=minutes):
        return False
    _move_up(incident, tiers, position, minutes, now, to_administration)
    return True


def _person_at(tier: EscalationTier, team: Team, holder: User | None) -> User | None:
    """
    Who a tier can give the ticket to right now, or None. Never the person
    who already holds it, never anyone deactivated or already holding
    MAX_ACTIVE_TICKETS, and a named person only while they are still a
    solver on the team.
    """
    if tier.escalate_to == "on_call":
        candidates = on_call_solvers(team)
    elif tier.escalate_to == "lead":
        candidates = [team.lead]
    else:
        person = tier.escalate_to_user
        on_team = (person is not None and person.role == "solver"
                   and TeamMember.objects.filter(user=person, team=team).exists())
        candidates = [person] if on_team else []
    for person in candidates:
        if (person is not None and person.is_active and person != holder
                and active_ticket_count(person) < MAX_ACTIVE_TICKETS):
            return person
    return None


def _move_up(incident: Incident, tiers: list[EscalationTier], position: int, minutes: float, now: datetime,
             to_administration: bool = False) -> None:
    """
    An overdue ticket leaves its tier for the first later tier that has
    somebody to take it. A tier with nobody available is passed over and
    named on the timeline. When no later tier has anyone, the ticket goes
    back to Open and is flagged as unassigned, and only the lead can hand
    it out again. A team whose lead ticked Administration on the policy
    page has it as the last tier: the timeline says the ticket was
    escalated to administration and the administrators are told with the
    lead. Without the tick the policy just runs out and the lead is told.
    """
    team = incident.assigned_team
    holder = incident.assigned_to
    author = holder or incident.reported_by
    severity = "" if SEVERITY_FACTOR.get(incident.priority, 1) == 1 else f" for a {incident.priority} ticket"
    reason = f"{_full_name(holder) if holder else 'Nobody'} did not start work within {_minutes(minutes)}{severity}"
    incident.escalated_at = now

    passed = []

    def skipped() -> str:
        if not passed:
            return ""
        return f" {'Tiers' if len(passed) > 1 else 'Tier'} {' and '.join(passed)} had nobody available."

    for index in range(position + 1, len(tiers)):
        person = _person_at(tiers[index], team, holder)
        if person is not None:
            _hand_to(incident, person, author, "escalation",
                     f"{reason}.{skipped()} Escalated to tier {index + 1}: {_full_name(person)}",
                     "escalated", f"escalated to you at tier {index + 1}", at=now, level=index,
                     tier=index + 1)
            return
        passed.append(str(index + 1))

    incident.assigned_to = None
    incident.status = "open"
    incident.is_unassigned_after_escalation = True
    incident.escalation_level = position + 1
    incident.escalation_timer_started_at = now
    incident.save()
    if not to_administration:
        # The policy just ends. The lead is told, or the administrators when there is no active lead.
        log_event(incident, author, "escalation",
                  f"{reason}.{skipped()} Escalation ran out: this ticket is unassigned and needs attention",
                  old_assignee=holder)
        for person in _lead_or_admins(team):
            if is_lead(person, team):
                action = "Open it and reassign it to a solver on call."
            else:
                action = f"{team.name} has no active lead to reassign it."
            notify(person, incident, "final_escalation",
                   f"{_ticket_label(incident)} ran out of escalation tiers and is unassigned. {action}")
        return

    # The lead ticked Administration on the policy page: it is the last tier,
    # one past the tiers people sit at. The administrators are told as well as the lead.
    log_event(incident, author, "escalation",
              f"{reason}.{skipped()} Escalated to administration: this ticket is unassigned and needs attention",
              old_assignee=holder, escalated_to_tier=len(tiers) + 1)
    lead = team.lead if team.lead is not None and team.lead.is_active else None
    told = f"{_ticket_label(incident)} escalated to administration and is unassigned."
    if lead is not None:
        notify(lead, incident, "administration", f"{told} Open it and reassign it to a solver on call.")
    for admin in _admins():
        if admin == lead:
            continue
        why = f"Nobody on {team.name} started work on it in time."
        if lead is None:
            why += f" {team.name} has no active lead to reassign it."
        notify(admin, incident, "administration", f"{told} {why}")
