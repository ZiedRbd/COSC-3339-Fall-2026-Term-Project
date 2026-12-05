import json
import random
from datetime import timedelta
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand
from django.utils import timezone

from ops.analytics import month_start
from ops.models import Incident, IncidentUpdate, PhotoReading, Service, TeamMember, User

PHOTOS = Path(settings.BASE_DIR) / "evaluation" / "snap_photos"
MARK = "Example data for the analytics tab."
# How many example tickets each of the three months before this one gets, the nearest month first
EARLIER_MONTHS = [18, 14, 10]
TITLES = [
    "No Wi-Fi in the library basement", "Printer jammed in the science lab", "Lights flickering in room 204",
    "Outlet sparks near the front desk", "Water fountain will not stop running", "Toilet overflowing on the second floor",
    "Wi-Fi drops every few minutes in Moody Hall", "Projector outlet is dead", "Hallway lights out by the stairs",
    "Library printer prints blank pages", "Slow Wi-Fi in the dining hall", "Sink leaking in the staff restroom",
    "Classroom lights stuck on all night", "Cannot connect to Wi-Fi in the gym", "Lab printer is out of toner",
    "Power strip keeps tripping in room 112", "Fountain water tastes of metal", "Wi-Fi login page will not load",
    "Restroom tap will not turn off", "Lights buzzing in the lecture hall", "Printer queue stuck for the whole lab",
    "No Wi-Fi in the east wing", "Outlet cover is cracked", "Drain blocked in the locker room",
]


# Adds example tickets for this calendar month and the three before it, each with a timeline of
# real-looking waits, so the Analytics tab and the ticket pages have
# something to show. A few get a photo and what Topper read from it.
# It only adds: no user, team, service or real ticket is changed, and no
# email or notification is sent, because the rows are written directly.
# Every example ticket ends resolved or closed, so none counts toward the
# tickets a solver holds. Running it again replaces its own examples.
# Run with: python manage.py seed_examples
class Command(BaseCommand):
    help = "Add finished example tickets for this month and the three before it, without touching anything real"

    def handle(self, *args: Any, **options: Any) -> None:
        chance = random.Random(7)
        now = timezone.now()
        start = month_start(now)
        # Running it again replaces what it added before, and touches nothing else
        PhotoReading.objects.filter(incident__description=MARK).delete()
        Incident.objects.filter(description=MARK).delete()

        services = list(Service.objects.filter(is_active=True, owning_team__isnull=False, owning_team__is_active=True).order_by("id"))
        # Wi-Fi gets the most tickets, the way it does on a real campus
        weighted = [service for service in services for _ in range(4 if "Wi-Fi" in service.name else 1)]
        reporters = list(User.objects.filter(role="reporter", is_active=True, is_superuser=False).order_by("id"))
        admin = User.objects.filter(is_superuser=True, is_active=True).first()


        def entry(ticket, when, kind, author, body, **fields):
            written = IncidentUpdate.objects.create(incident=ticket, author=author, update_type=kind, body=body, **fields)
            IncidentUpdate.objects.filter(pk=written.pk).update(created_at=when)


        made = []
        # The tickets made for each service, so a photo can go on one that fits it
        by_service = {}
        # This month and the three months before it, so that this month and all time differ on the
        # Analytics tab. An earlier month is a whole month, with fewer tickets the further back it is.
        months = [(start, now, len(TITLES))]
        for how_many in EARLIER_MONTHS:
            month_after = months[-1][0]
            months.append((month_start(month_after - timedelta(days=1)), month_after, how_many))
        # Oldest first, so the last month worked on is this one and its tickets are the ones that get a photo
        for start, now, how_many in reversed(months):
            by_service = {}
            for number, title in enumerate(TITLES[:how_many]):
                service = chance.choice(weighted)
                team = service.owning_team
                solvers = [membership.user for membership in TeamMember.objects.filter(team=team, user__role="solver", user__is_active=True)
                           .select_related("user").order_by("user_id")]
                if not solvers:
                    continue
                reporter = reporters[number % len(reporters)]
                solver = solvers[number % len(solvers)]
                severity = chance.choices(["critical", "high", "medium", "low"], weights=[2, 5, 8, 4])[0]
                # Filed somewhere between the first of the month and a little while ago
                filed = start + (now - start) * (0.03 + 0.9 * number / how_many)
                ticket = Incident.objects.create(title=title, description=MARK, service=service, priority=severity,
                                                 reported_by=reporter, assigned_team=team, assigned_to=solver, status="assigned")
                entry(ticket, filed, "created", reporter, f"Ticket created and routed to {team.name}")
                entry(ticket, filed + timedelta(seconds=5), "assignment", reporter,
                      f"Assigned to {solver.first_name} {solver.last_name}, on call for {team.name}", new_assignee=solver)
                moment, status, holder, level = filed, "assigned", solver, 0

                kind = number % 8
                if kind == 5:
                    # Nobody started in time and no later tier had anybody free
                    moment += timedelta(minutes=15)
                    if moment < now:
                        entry(ticket, moment, "escalation", solver, "Escalation ran out: this ticket is unassigned and needs attention",
                              old_assignee=solver)
                        status, holder = "open", None
                else:
                    if kind in (2, 6) and team.lead is not None:
                        # The on-call solver did not start in time, so the ticket moved up to the lead
                        moment += timedelta(minutes=5 if kind == 2 else 4)
                        if moment < now:
                            entry(ticket, moment, "escalation", solver, f"Escalated to tier 2: {team.lead.first_name} {team.lead.last_name}",
                                  old_assignee=solver, new_assignee=team.lead, escalated_to_tier=2)
                            holder, level = team.lead, 1
                    moment += timedelta(minutes=chance.choice([2, 3, 4, 6, 9, 12, 18, 25]))
                    if moment < now and kind != 7:
                        entry(ticket, moment, "status_change", holder, "Status changed from Assigned to In Progress",
                              old_status="assigned", new_status="in_progress")
                        status = "in_progress"
                        moment += timedelta(minutes=chance.choice([20, 35, 50, 75, 110, 160, 240]))
                        if moment < now and kind != 4:
                            entry(ticket, moment, "status_change", holder, "Status changed from In Progress to Resolved",
                                  old_status="in_progress", new_status="resolved")
                            status = "resolved"
                            moment += timedelta(minutes=30)
                            if moment < now and number % 2 == 0:
                                entry(ticket, moment, "status_change", holder, "Status changed from Resolved to Closed",
                                      old_status="resolved", new_status="closed")
                                status = "closed"
                    elif kind == 7 and moment < now:
                        # An administrator closed this one by an override, which is not counted as a solver's work
                        entry(ticket, moment, "override", admin, "Status changed from Assigned to Closed. Reason: reported twice",
                              old_status="assigned", new_status="closed")
                        status = "closed"

                if status not in ("resolved", "closed"):
                    # No example may stay with a solver: it would take up room that a real ticket needs
                    moment = min(moment + timedelta(minutes=20), now)
                    holder = holder or solver
                    entry(ticket, moment, "status_change", holder, "Status changed from In Progress to Resolved",
                          old_status="in_progress", new_status="resolved")
                    status = "resolved"
                Incident.objects.filter(pk=ticket.pk).update(
                    created_at=filed, status=status, assigned_to=holder, escalation_level=level,
                    resolved_at=moment if status in ("resolved", "closed") else None)
                made.append(status)
                by_service.setdefault(service.name, []).append(ticket)

        # A few of them get a photo, the way a ticket filed with Snap and Report has one
        labels = json.loads((PHOTOS / "labels.json").read_text(encoding="utf-8"))
        with_a_photo = 0
        for label in labels:
            fitting = [ticket for name in label["accepted_services"] for ticket in by_service.get(name, [])]
            if not label["for_the_presentation"] or not fitting:
                continue
            ticket = fitting[0]
            by_service[ticket.service.name].remove(ticket)
            ticket.refresh_from_db()
            severity = "critical" if label["must_be_critical"] else ticket.priority
            reading = PhotoReading(reporter=ticket.reported_by, incident=ticket, suggested_title=label["what_it_is"],
                                   suggested_description=label["what_it_is"] + ".", suggested_service=ticket.service,
                                   suggested_severity=severity, what_the_photo_shows=label["what_it_is"] + ".",
                                   what_to_check_first="Look at it on site before ordering any part.")
            with open(PHOTOS / label["file"], "rb") as stored:
                reading.photo.save(f"example-{label['file']}", File(stored), save=True)
            Incident.objects.filter(pk=ticket.pk).update(title=label["what_it_is"], priority=severity, photo=reading.photo.name)
            with_a_photo += 1
        self.stdout.write(f"{len(made)} example tickets added for {start:%B} and the three months before it, "
                          f"{with_a_photo} of them with a photo. "
                          f"All are finished, so none takes up a solver's room.")
