"""
The numbers on the Analytics tab of the administrator console.

Everything is worked out from what the system already records. A ticket
says when it was filed, and its timeline says when a solver started work
on it, when it was resolved, when it escalated and to which tier, and
when somebody used an override.

The tab shows one period at a time: this month, an earlier month the
administrator picks, or all time. Every number is given for that period
and, beside it, for all time.

Three rules hold for every number here:

- A month is a calendar month in the site's time zone: from the first
  day at midnight to the first day of the next month. "This month" runs
  until now. It is not the last 30 days.
- A removed ticket is not counted anywhere. It was spam or a mistake,
  so it says nothing about the work. Removed users and removed services
  still count and stay in the lists, marked as removed, because what
  they did happened.
- An override is not a solver's work. A ticket an administrator or a
  lead forced to In Progress or Resolved is left out of the two response
  times and out of the top responders, and overrides are counted on
  their own.

Each function answers one question and returns plain values, so each is
tested alone. everything() gathers them for the page.
"""
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.db.models import Count, F, Min, Q, QuerySet
from django.utils import timezone

from .json_settings import SETTINGS
from .models import Incident, IncidentUpdate, PhotoReading, User

# How many rows a top list shows
TOP_LIST_LENGTH = SETTINGS["analytics"]["rows_in_a_top_list"]
# The severities in the order the page lists them, the most urgent first
SEVERITY_ROWS = [("critical", "Critical"), ("high", "High"), ("medium", "Medium"), ("low", "Low")]
FINISHED = ("resolved", "closed")


# ── Periods ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Period:
    """
    The stretch of time the tab shows numbers for: one calendar month,
    or all time. `value` is how the address of the page names it,
    "2026-11" or "all". `start` and `end` are empty for all time, and
    `end` is the first moment that is no longer part of the month.
    """
    value: str
    name: str
    start: datetime | None
    end: datetime | None
    is_this_month: bool = False

    @property
    def is_all_time(self) -> bool:
        return self.start is None

    def within(self, field: str) -> Q:
        """The condition that keeps the rows whose `field` falls in this period."""
        if self.start is None:
            return Q(pk__isnull=False)
        return Q(**{f"{field}__gte": self.start, f"{field}__lt": self.end})

    def holds(self, moment: datetime) -> bool:
        return self.start is None or self.start <= moment < self.end


def month_start(now: datetime | None = None) -> datetime:
    """The first moment of the calendar month that `now` falls in, in the site's time zone."""
    local_now = timezone.localtime(now or timezone.now())
    return local_now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _next_month(start: datetime) -> datetime:
    """The first moment of the month after the one that starts at `start`."""
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    # Built again from the date, so a month that begins after a clock change gets the right offset
    return timezone.make_aware(datetime(year, month, 1), start.tzinfo)


def _month(start: datetime, now: datetime) -> Period:
    return Period(value=f"{start:%Y-%m}", name=f"{start:%B %Y}", start=start, end=_next_month(start),
                  is_this_month=start == month_start(now))


def this_month(now: datetime | None = None) -> Period:
    now = now or timezone.now()
    return _month(month_start(now), now)


def all_time() -> Period:
    return Period(value="all", name="All time", start=None, end=None)


def months_to_choose(now: datetime | None = None) -> list[Period]:
    """
    Every month the administrator can pick, the newest first: from the
    month the first ticket was filed in to this month. With no tickets
    there is only this month.
    """
    now = now or timezone.now()
    newest = month_start(now)
    first_filed = Incident.objects.aggregate(first=Min("created_at"))["first"]
    oldest = month_start(first_filed) if first_filed else newest
    months, start = [], min(oldest, newest)
    while start <= newest:
        months.append(_month(start, now))
        start = _next_month(start)
    return months[::-1]


def period_for(chosen: str | None, now: datetime | None = None, months: list[Period] | None = None) -> Period:
    """
    The period an address asks for: "all" for all time, or a month
    written like 2026-11. Anything else, and any month that is not one
    of the months to choose from, is this month. A caller that already
    has the months to choose from passes them, to save asking again.
    """
    now = now or timezone.now()
    if chosen == "all":
        return all_time()
    if chosen and re.fullmatch(r"\d{4}-\d{2}", chosen):
        for month in months if months is not None else months_to_choose(now):
            if month.value == chosen:
                return month
    return this_month(now)


# ── Small helpers ─────────────────────────────────────────────────────


def counted_tickets() -> QuerySet[Incident]:
    """Every ticket the analytics count: all of them but the removed ones."""
    return Incident.objects.filter(is_deleted=False)


def in_parts(duration: timedelta | None) -> list[tuple[str, str]]:
    """
    A stretch of time as the page prints it, a large number and a small
    unit for each part: [("1", "hour"), ("12", "minutes")]. The two
    largest units only, because nobody needs the minutes of a wait that
    took days. Empty when there is nothing to measure.
    """
    if duration is None:
        return []
    minutes = int(duration.total_seconds() // 60)
    if minutes < 1:
        return [("Under 1", "minute")]

    def counted(number: int, unit: str) -> tuple[str, str]:
        return str(number), unit if number == 1 else f"{unit}s"

    days, hours, minutes = minutes // 1440, (minutes % 1440) // 60, minutes % 60
    if days:
        return [counted(days, "day")] + ([counted(hours, "hour")] if hours else [])
    if hours:
        return [counted(hours, "hour")] + ([counted(minutes, "minute")] if minutes else [])
    return [counted(minutes, "minute")]


def in_words(duration: timedelta | None) -> str:
    """The same stretch of time as one phrase: "1 hour 12 minutes"."""
    parts = in_parts(duration)
    return " ".join(f"{number} {unit}" for number, unit in parts) if parts else "Nothing to measure yet"


def _count(period: Period, what: str = "pk", when: str = "created_at", distinct: bool = False) -> Count:
    """A count of the rows whose `when` falls in the period."""
    return Count(what, distinct=distinct, filter=period.within(when))


def _mean(waits: list[timedelta]) -> timedelta | None:
    return sum(waits, timedelta()) / len(waits) if waits else None


# ── The numbers ───────────────────────────────────────────────────────


def totals(period: Period) -> dict[str, int]:
    """
    How many users ever registered and how many tickets were filed, in
    the period and for all time. A removed user is still a registered
    user. Removed tickets are counted apart.
    """
    tickets = Incident.objects.aggregate(
        all_time=Count("pk", filter=Q(is_deleted=False)),
        in_period=Count("pk", filter=Q(is_deleted=False) & period.within("created_at")),
        removed=Count("pk", filter=Q(is_deleted=True)),
    )
    users = User.objects.aggregate(registered=Count("pk"), removed=Count("pk", filter=Q(is_active=False)))
    return {"registered_users": users["registered"], "removed_users": users["removed"],
            "tickets": tickets["all_time"], "tickets_in_period": tickets["in_period"],
            "removed_tickets": tickets["removed"]}


def response_times(period: Period) -> dict[str, dict[str, Any]]:
    """
    Mean time to acknowledge and mean time to resolve, in the period and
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
        all_time_waits = [moved_at - filed_at for filed_at, moved_at in moments.values()]
        waits_in_period = [moved_at - filed_at for filed_at, moved_at in moments.values() if period.holds(moved_at)]
        return {"in_period": _mean(waits_in_period), "all_time": _mean(all_time_waits),
                "tickets_in_period": len(waits_in_period), "tickets_all_time": len(all_time_waits)}

    return {"acknowledge": means(first_started), "resolve": means(last_resolved)}


def overrides(period: Period) -> dict[str, int]:
    """How many times a ticket was overridden, in the period and for all time."""
    return IncidentUpdate.objects.filter(update_type="override", incident__is_deleted=False).aggregate(
        in_period=_count(period), all_time=Count("pk"))


def snap_and_report(period: Period) -> dict[str, int | None]:
    """
    Tickets filed with a photo in the period, and how often the reporter
    kept the service the AI picked. The service of a ticket cannot be
    changed after it is filed, so comparing the two today says what the
    reporter chose that day. A removed ticket is not counted.
    """
    filed = PhotoReading.objects.filter(incident__is_deleted=False).filter(period.within("incident__created_at"))
    counted = filed.aggregate(
        with_a_photo=Count("pk"),
        with_a_suggestion=Count("pk", filter=Q(suggested_service__isnull=False)),
        service_kept=Count("pk", filter=Q(suggested_service=F("incident__service"))),
    )
    suggested = counted["with_a_suggestion"]
    # No percent until the AI has suggested at least one service: nothing out of nothing is not zero percent
    counted["percent_kept"] = round(100 * counted["service_kept"] / suggested) if suggested else None
    return counted


def _rows(counts: list[dict[str, Any]], which: str, limit: int | None, keep_empty: bool) -> dict[str, Any]:
    """
    One list of bars. A ranked list puts the largest count first, names
    in order where counts tie, and is cut to `limit` rows. A list that
    keeps its empty rows stays in the order given, as the severities do.
    Each row carries its share of the total, which is taken over every
    row and not only the ones shown, and the length of its bar, which
    is measured against the longest bar in the list.
    """
    total = sum(row[which] for row in counts)
    if keep_empty:
        shown = counts
    else:
        shown = sorted((row for row in counts if row[which]), key=lambda row: (-row[which], row["name"]))[:limit]
    longest = max((row[which] for row in shown), default=0)
    return {"total": total, "rows": [
        {"name": row["name"], "removed": row.get("removed", False), "key": row.get("key", ""), "count": row[which],
         "percent_of_total": round(100 * row[which] / total) if total else 0,
         "bar_length": round(100 * row[which] / longest, 1) if longest else 0.0}
        for row in shown]}


def _listed(counts: list[dict[str, Any]], limit: int | None = None, keep_empty: bool = False) -> dict[str, Any]:
    """The same list for the period and for all time."""
    return {which: _rows(counts, which, limit, keep_empty) for which in ("in_period", "all_time")}


def top_services(period: Period) -> dict[str, Any]:
    """The services with the most tickets filed against them. A removed service is listed and marked."""
    counts = counted_tickets().values("service__name", "service__is_active").annotate(
        all_time=Count("pk"), in_period=_count(period))
    return _listed([{"name": row["service__name"], "removed": not row["service__is_active"],
                     "all_time": row["all_time"], "in_period": row["in_period"]} for row in counts],
                   limit=TOP_LIST_LENGTH)


def top_responders(period: Period) -> dict[str, Any]:
    """
    The solvers who resolved the most tickets. A ticket counts once for a
    solver however many times they resolved it, and an override is not a
    resolution. A removed solver is listed and marked.
    """
    resolutions = IncidentUpdate.objects.filter(update_type="status_change", new_status="resolved",
                                                incident__is_deleted=False)
    counts = resolutions.values("author", "author__first_name", "author__last_name", "author__email",
                                "author__is_active").annotate(
        all_time=Count("incident", distinct=True), in_period=_count(period, "incident", distinct=True))
    return _listed(
        [{"name": f"{row['author__first_name']} {row['author__last_name']}".strip() or row["author__email"],
          "removed": not row["author__is_active"], "all_time": row["all_time"], "in_period": row["in_period"]}
         for row in counts],
        limit=TOP_LIST_LENGTH)


def tickets_by_severity(period: Period) -> dict[str, Any]:
    """How many tickets were filed at each severity. All four are listed, the most urgent first, even at zero."""
    counted = {row["priority"]: row for row in counted_tickets().values("priority").annotate(
        all_time=Count("pk"), in_period=_count(period))}
    nothing = {"all_time": 0, "in_period": 0}
    return _listed([{"name": label, "key": severity, "all_time": counted.get(severity, nothing)["all_time"],
                     "in_period": counted.get(severity, nothing)["in_period"]}
                    for severity, label in SEVERITY_ROWS],
                   keep_empty=True)


def escalations(period: Period) -> dict[str, Any]:
    """
    How many times a ticket escalated, and to which tier. An escalation
    that found no tier with anybody free is listed last, as the policy
    running out.
    """
    by_tier = (IncidentUpdate.objects.filter(update_type="escalation", incident__is_deleted=False)
               .values("escalated_to_tier").annotate(all_time=Count("pk"), in_period=_count(period)))
    # Tier 2, tier 3 and so on in order, and the escalations with no tier after them
    in_tier_order = sorted(by_tier, key=lambda row: (row["escalated_to_tier"] is None, row["escalated_to_tier"] or 0))
    return _listed(
        [{"name": f"Tier {row['escalated_to_tier']}" if row["escalated_to_tier"] else "No tier left",
          "all_time": row["all_time"], "in_period": row["in_period"]} for row in in_tier_order],
        keep_empty=True)


def tickets_over_time(period: Period, now: datetime | None = None) -> dict[str, Any]:
    """
    Tickets filed day by day through a month, or month by month for all
    time. Every day and every month is there, the empty ones too, so a
    quiet stretch shows as a gap and is not squeezed out. In the month
    that is still running, the days that have not come yet are there as
    well and marked, so the chart keeps the shape of a whole month.
    """
    now = timezone.localtime(now or timezone.now())
    filed = [timezone.localtime(moment) for moment in
             counted_tickets().filter(period.within("created_at")).values_list("created_at", flat=True)]
    if period.is_all_time:
        counted = {}
        for moment in filed:
            counted[(moment.year, moment.month)] = counted.get((moment.year, moment.month), 0) + 1
        start = month_start(min(filed)) if filed else month_start(now)
        columns = []
        while start <= now:
            columns.append({"label": f"{start:%b}", "name": f"{start:%B %Y}", "is_ahead": False,
                            "count": counted.get((start.year, start.month), 0)})
            start = _next_month(start)
    else:
        counted = {}
        for moment in filed:
            counted[moment.date()] = counted.get(moment.date(), 0) + 1
        last_day = (period.end - timedelta(days=1)).date()
        day, columns = period.start.date(), []
        while day <= last_day:
            columns.append({"label": str(day.day), "name": f"{day:%B} {day.day}", "is_ahead": day > now.date(),
                            "count": counted.get(day, 0)})
            day += timedelta(days=1)
    highest = max((column["count"] for column in columns), default=0)
    for column in columns:
        column["height"] = round(100 * column["count"] / highest, 1) if highest else 0.0
        column["is_highest"] = bool(highest) and column["count"] == highest
    return {"columns": columns, "total": len(filed), "highest": highest, "by": "month" if period.is_all_time else "day"}


def _phrases(period: Period) -> dict[str, str]:
    """The sentences of the page that name the period: what a list is a share of, and what an empty one says."""
    if period.is_all_time:
        return {
            "span": "Every ticket ever filed.",
            "of_tickets": "every ticket filed", "of_escalations": "every escalation",
            "of_resolutions": "every ticket a solver resolved",
            "no_tickets": "No tickets have been filed yet.", "no_escalations": "No ticket has escalated yet.",
            "no_resolutions": "No solver has resolved a ticket yet.",
        }
    when = "this month" if period.is_this_month else f"in {period.name}"
    span = f"From {period.start:%B} {period.start.day} until now." if period.is_this_month else f"The whole of {period.name}."
    return {
        "span": span,
        "of_tickets": f"the tickets filed {when}", "of_escalations": f"the escalations {when}",
        "of_resolutions": f"the tickets solvers resolved {when}",
        "no_tickets": f"No tickets were filed {when}.", "no_escalations": f"No ticket escalated {when}.",
        "no_resolutions": f"No solver resolved a ticket {when}.",
    }


def everything(now: datetime | None = None, chosen: str | None = None) -> dict[str, Any]:
    """
    All the numbers of the Analytics tab for the period the address asks
    for, with the times ready to print, and the months the administrator
    can move to.
    """
    now = now or timezone.now()
    months = months_to_choose(now)
    period = period_for(chosen, now, months)
    times = response_times(period)
    for measured in times.values():
        for which in ("in_period", "all_time"):
            measured[f"{which}_in_parts"] = in_parts(measured[which])
            measured[f"{which}_in_words"] = in_words(measured[which])
    # The months on either side of the one shown, for the two arrows. All time has neither.
    position = next((index for index, month in enumerate(months) if month.value == period.value), None)
    newer = months[position - 1] if position not in (None, 0) else None
    older = months[position + 1] if position is not None and position + 1 < len(months) else None
    return {
        "period": period,
        "phrases": _phrases(period),
        "months": months,
        "newer_month": newer,
        "older_month": older,
        "totals": totals(period),
        "response_times": times,
        "overrides": overrides(period),
        "snap_and_report": snap_and_report(period),
        "escalations": escalations(period),
        "severity": tickets_by_severity(period),
        "top_services": top_services(period),
        "top_responders": top_responders(period),
        "over_time": tickets_over_time(period, now),
        "rows_in_a_top_list": TOP_LIST_LENGTH,
    }
