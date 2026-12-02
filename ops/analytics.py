"""
The numbers on the Analytics tab of the administrator console.

Everything is worked out from what the system already records. A ticket
says when it was filed, and its timeline says when a solver started work
on it, when it was resolved, when it escalated and to which tier, and
when somebody used an override.

Three rules hold for every number here:

- "This month" is the calendar month in the site's time zone: from the
  first day of the month at midnight until now. It is not the last 30
  days.
- A removed ticket is not counted anywhere. It was spam or a mistake,
  so it says nothing about the work. Removed users and removed services
  stay in the lists, marked as removed, because their work happened.
- An override is not a solver's work. A ticket an administrator or a
  lead forced to In Progress or Resolved is left out of the two response
  times and out of the top responders, and overrides are counted on
  their own.

Each function answers one question and returns plain values, so each is
tested alone. everything() gathers them for the page.
"""
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, Q, QuerySet
from django.utils import timezone

from .json_settings import SETTINGS
from .models import Incident, IncidentUpdate, User

# How many rows a top list shows
TOP_LIST_LENGTH = SETTINGS["analytics"]["rows_in_a_top_list"]
# The severities in the order the page lists them, the most urgent first
SEVERITY_ROWS = [("critical", "Critical"), ("high", "High"), ("medium", "Medium"), ("low", "Low")]
FINISHED = ("resolved", "closed")


def month_start(now: datetime | None = None) -> datetime:
    """The first moment of the calendar month that `now` falls in, in the site's time zone."""
    local_now = timezone.localtime(now or timezone.now())
    return local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def counted_tickets() -> QuerySet[Incident]:
    """Every ticket the analytics count: all of them but the removed ones."""
    return Incident.objects.filter(is_deleted=False)


def in_words(duration: timedelta | None) -> str:
    """
    A stretch of time the way a person says it: "4 minutes",
    "1 hour 12 minutes", "2 days 3 hours". The two largest units only,
    because nobody needs the minutes of a wait that took days.
    """
    if duration is None:
        return "Nothing to measure yet"
    minutes = int(duration.total_seconds() // 60)
    if minutes < 1:
        return "Under 1 minute"

    def counted(number: int, unit: str) -> str:
        return f"{number} {unit}{'' if number == 1 else 's'}"

    days, hours, minutes = minutes // 1440, (minutes % 1440) // 60, minutes % 60
    if days:
        return counted(days, "day") + (f" {counted(hours, 'hour')}" if hours else "")
    if hours:
        return counted(hours, "hour") + (f" {counted(minutes, 'minute')}" if minutes else "")
    return counted(minutes, "minute")


def totals(now: datetime | None = None) -> dict[str, int]:
    """How many users and tickets there are, and how many tickets were filed this month."""
    start = month_start(now)
    tickets = Incident.objects.aggregate(
        all_time=Count("pk", filter=Q(is_deleted=False)),
        this_month=Count("pk", filter=Q(is_deleted=False, created_at__gte=start)),
        removed=Count("pk", filter=Q(is_deleted=True)),
    )
    users = User.objects.aggregate(active=Count("pk", filter=Q(is_active=True)),
                                   removed=Count("pk", filter=Q(is_active=False)))
    return {"users": users["active"], "removed_users": users["removed"], "tickets": tickets["all_time"],
            "tickets_this_month": tickets["this_month"], "removed_tickets": tickets["removed"]}


def _mean(waits: list[timedelta]) -> timedelta | None:
    return sum(waits, timedelta()) / len(waits) if waits else None


def response_times(now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """
    Mean time to acknowledge and mean time to resolve, this month and
    for all time, with how many tickets each mean is taken over.

    Acknowledged is the moment a solver first moved the ticket to In
    Progress. Resolved is the moment a solver last moved it to Resolved,
    and only for a ticket that is finished now: one that was reopened
    and is being worked on again is not resolved. Both waits are
    measured from the moment the ticket was filed. A wait belongs to
    the month its acknowledgement or its resolution happened in.

    The timeline writes a solver's own move as a "status_change" entry
    and an override as an "override" entry, so reading only the first
    kind leaves the overrides out.
    """
    start = month_start(now)
    moves = (
        IncidentUpdate.objects
        .filter(update_type="status_change", new_status__in=("in_progress", "resolved"), incident__is_deleted=False)
        .order_by("created_at", "pk")
        .values_list("incident_id", "new_status", "created_at", "incident__created_at", "incident__status")
    )
    # ticket id -> (when it was filed, when the move happened)
    first_started, last_resolved = {}, {}
    for ticket_id, new_status, moved_at, filed_at, status_now in moves:
        if new_status == "in_progress":
            # The moves come oldest first, so the first one seen is the acknowledgement
            first_started.setdefault(ticket_id, (filed_at, moved_at))
        elif status_now in FINISHED:
            # A later resolution replaces an earlier one, so the last one stays
            last_resolved[ticket_id] = (filed_at, moved_at)

    def means(moments: dict[int, tuple[datetime, datetime]]) -> dict[str, Any]:
        all_time = [moved_at - filed_at for filed_at, moved_at in moments.values()]
        this_month = [moved_at - filed_at for filed_at, moved_at in moments.values() if moved_at >= start]
        return {"this_month": _mean(this_month), "all_time": _mean(all_time),
                "tickets_this_month": len(this_month), "tickets_all_time": len(all_time)}

    return {"acknowledge": means(first_started), "resolve": means(last_resolved)}


def overrides(now: datetime | None = None) -> dict[str, int]:
    """How many times a ticket was overridden, this month and for all time."""
    return IncidentUpdate.objects.filter(update_type="override", incident__is_deleted=False).aggregate(
        this_month=Count("pk", filter=Q(created_at__gte=month_start(now))), all_time=Count("pk"))


def _ranked(counts: list[dict[str, Any]], period: str, total: int, limit: int | None) -> list[dict[str, Any]]:
    """
    Rows for one bar list: the largest count first, names in order where
    counts tie, cut to `limit` rows when one is given. Each row carries
    its share of the total and the length of its bar, which is measured
    against the longest bar in the list.
    """
    rows = sorted((row for row in counts if row[period]), key=lambda row: (-row[period], row["name"]))
    if limit is not None:
        rows = rows[:limit]
    longest = rows[0][period] if rows else 0
    return [{"name": row["name"], "removed": row.get("removed", False), "count": row[period],
             "percent_of_total": round(100 * row[period] / total) if total else 0,
             "bar_length": round(100 * row[period] / longest, 1)}
            for row in rows]


def _both_periods(counts: list[dict[str, Any]], limit: int | None = None, keep_empty: bool = False) -> dict[str, Any]:
    """The same list for this month and for all time, each with the total its shares are taken from."""
    listed = {}
    for period in ("this_month", "all_time"):
        total = sum(row[period] for row in counts)
        if keep_empty:
            # Every row is shown in the order given, the empty ones too, as the severities are
            longest = max((row[period] for row in counts), default=0)
            rows = [{"name": row["name"], "removed": False, "count": row[period],
                     "percent_of_total": round(100 * row[period] / total) if total else 0,
                     "bar_length": round(100 * row[period] / longest, 1) if longest else 0}
                    for row in counts]
        else:
            rows = _ranked(counts, period, total, limit)
        listed[period] = {"rows": rows, "total": total}
    return listed


def top_services(now: datetime | None = None) -> dict[str, Any]:
    """The services with the most tickets filed against them. A removed service is listed and marked."""
    start = month_start(now)
    counts = counted_tickets().values("service__name", "service__is_active").annotate(
        all_time=Count("pk"), this_month=Count("pk", filter=Q(created_at__gte=start)))
    return _both_periods([{"name": row["service__name"], "removed": not row["service__is_active"],
                           "all_time": row["all_time"], "this_month": row["this_month"]} for row in counts],
                         limit=TOP_LIST_LENGTH)


def top_responders(now: datetime | None = None) -> dict[str, Any]:
    """
    The solvers who resolved the most tickets. A ticket counts once for a
    solver however many times they resolved it, and an override is not a
    resolution. A removed solver is listed and marked.
    """
    start = month_start(now)
    resolutions = IncidentUpdate.objects.filter(update_type="status_change", new_status="resolved",
                                                incident__is_deleted=False)
    counts = resolutions.values("author", "author__first_name", "author__last_name", "author__email",
                                "author__is_active").annotate(
        all_time=Count("incident", distinct=True),
        this_month=Count("incident", distinct=True, filter=Q(created_at__gte=start)))
    return _both_periods(
        [{"name": f"{row['author__first_name']} {row['author__last_name']}".strip() or row["author__email"],
          "removed": not row["author__is_active"], "all_time": row["all_time"], "this_month": row["this_month"]}
         for row in counts],
        limit=TOP_LIST_LENGTH)


def tickets_by_severity(now: datetime | None = None) -> dict[str, Any]:
    """How many tickets were filed at each severity. All four are listed, the most urgent first, even at zero."""
    start = month_start(now)
    counted = {row["priority"]: row for row in counted_tickets().values("priority").annotate(
        all_time=Count("pk"), this_month=Count("pk", filter=Q(created_at__gte=start)))}
    nothing = {"all_time": 0, "this_month": 0}
    return _both_periods([{"name": label, "all_time": counted.get(severity, nothing)["all_time"],
                           "this_month": counted.get(severity, nothing)["this_month"]}
                          for severity, label in SEVERITY_ROWS],
                         keep_empty=True)


def escalations(now: datetime | None = None) -> dict[str, Any]:
    """
    How many times a ticket escalated, and to which tier. An escalation
    that found no tier with anybody free is listed last, as the policy
    running out.
    """
    start = month_start(now)
    by_tier = (IncidentUpdate.objects.filter(update_type="escalation", incident__is_deleted=False)
               .values("escalated_to_tier")
               .annotate(all_time=Count("pk"), this_month=Count("pk", filter=Q(created_at__gte=start))))
    # Tier 2, tier 3 and so on in order, and the escalations with no tier after them
    in_tier_order = sorted(by_tier, key=lambda row: (row["escalated_to_tier"] is None, row["escalated_to_tier"] or 0))
    return _both_periods(
        [{"name": f"Tier {row['escalated_to_tier']}" if row["escalated_to_tier"] else "No tier left",
          "all_time": row["all_time"], "this_month": row["this_month"]} for row in in_tier_order],
        keep_empty=True)


def everything(now: datetime | None = None) -> dict[str, Any]:
    """All the numbers of the Analytics tab, with the times already in words."""
    now = now or timezone.now()
    start = month_start(now)
    times = response_times(now)
    for measured in times.values():
        measured["this_month_in_words"] = in_words(measured["this_month"])
        measured["all_time_in_words"] = in_words(measured["all_time"])
    return {
        "month_name": f"{start:%B %Y}",
        "month_started": start,
        "totals": totals(now),
        "response_times": times,
        "overrides": overrides(now),
        "escalations": escalations(now),
        "severity": tickets_by_severity(now),
        "top_services": top_services(now),
        "top_responders": top_responders(now),
        "rows_in_a_top_list": TOP_LIST_LENGTH,
    }
