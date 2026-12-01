"""
Outage banners.

When several people report the same service within a few minutes, it is
almost certainly one problem and not several. The system then opens an
outage for that service by itself, and a banner on every page tells
everybody, signed in or not, that the problem is known. An administrator
can also announce an outage by hand, change the message of any banner,
and end any outage, including the ones the system opened.

How many tickets, within how many minutes, and the message the system
writes are all in config/settings.json.

Nothing is erased here either: ending an outage takes the banner down
and keeps the row, with when it ended and who ended it.

check_for_outage() runs when a ticket is filed, so the banner goes up
with the ticket that reaches the number. The minute job runs
check_for_outages() and end_finished_outages() as well. The functions an
administrator uses return an Outcome, like the rules in ops/removal.py.
"""
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Count, Max, QuerySet
from django.utils import timezone

from .access import is_admin
from .json_settings import SETTINGS
from .models import Incident, Outage, Service, User
from .notifications import notify
from .outcome import Outcome, done, refused
from .removal import ADMIN_ONLY, UNFINISHED, _lock
from .scheduling import _admins, _minutes, _tickets
from .timeline import clean_reason

BANNER = SETTINGS["outage_banner"]
# This many unfinished tickets against one service, filed within this long, open an outage
TICKETS_THAT_OPEN_AN_OUTAGE = BANNER["tickets_on_one_service_that_open_an_outage"]
FILED_WITHIN = timedelta(minutes=BANNER["minutes_those_tickets_are_filed_within"])
MIN_MESSAGE = BANNER["message_min_characters"]
MAX_MESSAGE = BANNER["message_max_characters"]


def open_outages() -> QuerySet[Outage]:
    """The outages whose banner is showing, the oldest first."""
    return Outage.objects.filter(ended_at__isnull=True).select_related("service").order_by("started_at", "pk")


def _reports(service: Service, since: datetime) -> QuerySet[Incident]:
    """The unfinished tickets against a service that were filed after a moment."""
    return Incident.objects.filter(service=service, is_deleted=False, status__in=UNFINISHED, created_at__gt=since)


def _counted_since(service: Service, now: datetime) -> datetime:
    """
    The moment from which tickets count toward a new outage: the start
    of the last few minutes, or the end of the service's last outage
    when that is later. Without the second part, a banner an
    administrator has just taken down would go straight back up on the
    very same tickets.
    """
    minutes_ago = now - FILED_WITHIN
    last_end = Outage.objects.filter(service=service, ended_at__isnull=False).aggregate(last=Max("ended_at"))["last"]
    return max(minutes_ago, last_end) if last_end else minutes_ago


def _tell_who_runs_the_service(outage: Outage, reports: int) -> None:
    """
    A banner went up by itself, so the people who can act on it hear
    about it: every administrator, and the lead of the team that owns
    the service. Somebody who is both is told once.
    """
    service = outage.service
    people = {person.pk: person for person in _admins()}
    lead = service.owning_team.lead if service.owning_team is not None else None
    if lead is not None:
        people[lead.pk] = lead
    for person in people.values():
        notify(person, None, "outage",
               f"An outage banner is now showing for {service.name}: {_tickets(reports)} were filed in "
               f"{_minutes(BANNER['minutes_those_tickets_are_filed_within'])}. It comes down when those tickets are "
               f"finished, or when an administrator ends it.")


@transaction.atomic
def check_for_outage(service: Service | None, now: datetime | None = None) -> Outage | None:
    """
    Open an outage for this service when enough unfinished tickets were
    filed against it in the last few minutes and it has no banner yet.
    Returns the outage it opened, or None when it opened nothing.
    """
    if service is None:
        return None
    now = now or timezone.now()
    # The usual case is too few tickets, and that needs no lock
    if _reports(service, _counted_since(service, now)).count() < TICKETS_THAT_OPEN_AN_OUTAGE:
        return None
    # One request at a time decides for a service. Two tickets filed at the
    # same moment then open one banner: the second request waits here and
    # finds the banner the first one opened.
    service = Service.objects.select_for_update(no_key=True).get(pk=service.pk)
    if not service.is_active or Outage.objects.filter(service=service, ended_at__isnull=True).exists():
        return None
    reports = _reports(service, _counted_since(service, now)).count()
    if reports < TICKETS_THAT_OPEN_AN_OUTAGE:
        return None
    outage = Outage.objects.create(service=service, started_at=now,
                                   message=BANNER["message_the_system_writes"].format(service=service.name))
    _tell_who_runs_the_service(outage, reports)
    return outage


def check_for_outages(now: datetime | None = None) -> int:
    """
    The minute job's look at every service at once. One query finds the
    services with enough recent tickets, and only those are checked.
    Returns how many outages it opened.
    """
    now = now or timezone.now()
    busy_service_ids = (
        Incident.objects.filter(is_deleted=False, status__in=UNFINISHED, created_at__gt=now - FILED_WITHIN,
                                service__is_active=True)
        .values("service").annotate(reports=Count("pk")).filter(reports__gte=TICKETS_THAT_OPEN_AN_OUTAGE)
        .values_list("service", flat=True)
    )
    services = Service.objects.filter(pk__in=list(busy_service_ids)).order_by("pk")
    return sum(1 for service in services if check_for_outage(service, now) is not None)


def end_finished_outages(now: datetime | None = None) -> int:
    """
    An outage the system opened ends by itself once the tickets behind
    it are finished: no unfinished ticket against its service is left
    from the minutes that opened it, or from the time since. The banner
    tells people not to report the problem again, so tickets no longer
    arriving says nothing; the tickets being resolved does. An outage an
    administrator announced stays until an administrator ends it.
    Returns how many ended.
    """
    now = now or timezone.now()
    ended = 0
    for outage in open_outages().filter(created_by__isnull=True, service__isnull=False):
        if not _reports(outage.service, outage.started_at - FILED_WITHIN).exists():
            outage.ended_at = now
            outage.save(update_fields=["ended_at"])
            ended += 1
    return ended


# ── What an administrator does ────────────────────────────────────────


def message_problem(message: str) -> str | None:
    """The sentence saying what is wrong with a banner message, or None when it is fine."""
    if not message:
        return "Write the message the banner shows"
    if len(message) < MIN_MESSAGE:
        return f"The message needs at least {MIN_MESSAGE} characters"
    if len(message) > MAX_MESSAGE:
        return f"The message can be at most {MAX_MESSAGE} characters"
    return None


@transaction.atomic
def announce_outage(by: User, message: str | None, service: Service | None = None) -> Outcome:
    """
    An administrator puts a banner up. With a service it is about that
    service, which can have one banner at a time. With none it is an
    announcement about no one service.
    """
    if not is_admin(by):
        return refused(ADMIN_ONLY)
    message = clean_reason(message)
    problem = message_problem(message)
    if problem:
        return refused(problem)
    if service is not None:
        service = Service.objects.select_for_update(no_key=True).get(pk=service.pk)
        if not service.is_active:
            return refused(f"{service.name} was removed, so it cannot have an outage banner")
        if Outage.objects.filter(service=service, ended_at__isnull=True).exists():
            return refused(f"{service.name} already has an outage banner. Change its message or end it first.")
    Outage.objects.create(service=service, message=message, created_by=by)
    return done("The banner is now showing on every page.")


@transaction.atomic
def change_outage_message(outage: Outage, by: User, message: str | None) -> Outcome:
    """The banner of an open outage gets new words. Whoever opened it, the system or a person, stays on record."""
    if not is_admin(by):
        return refused(ADMIN_ONLY)
    _lock(outage)
    if outage.ended_at is not None:
        return refused("This outage has ended. Announce a new one to show a banner again.")
    message = clean_reason(message)
    problem = message_problem(message)
    if problem:
        return refused(problem)
    outage.message = message
    outage.save(update_fields=["message"])
    return done("The banner now shows the new message.")


@transaction.atomic
def end_outage(outage: Outage, by: User) -> Outcome:
    """The banner comes down. The outage stays in the list as history, with who ended it and when."""
    if not is_admin(by):
        return refused(ADMIN_ONLY)
    _lock(outage)
    if outage.ended_at is not None:
        return refused("This outage has already ended")
    outage.ended_at = timezone.now()
    outage.ended_by = by
    outage.save(update_fields=["ended_at", "ended_by"])
    return done("The banner was taken down. The outage stays in the list as history.")
