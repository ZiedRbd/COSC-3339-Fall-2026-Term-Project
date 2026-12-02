"""The numbers on the Analytics tab: what each one counts, what it leaves out, and what the tab shows."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ops import analytics
from ops.analytics import (escalations, everything, in_words, month_start, overrides, response_times, tickets_by_severity,
                           top_responders, top_services, totals)
from ops.json_settings import SETTINGS
from ops.models import Incident, IncidentUpdate, Service
from ops.tests.helpers import Campus

CHICAGO = ZoneInfo("America/Chicago")
# The moment every calculation below is asked for: the middle of December
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=CHICAGO)


def on(day, hour=12, minute=0, month=12):
    """A moment in 2026 on the site's clock."""
    return datetime(2026, month, day, hour, minute, tzinfo=CHICAGO)


class AnalyticsCase(Campus):
    def filed(self, when, title="Leak", **fields):
        ticket = self.ticket(title, **fields)
        Incident.objects.filter(pk=ticket.pk).update(created_at=when)
        ticket.refresh_from_db()
        return ticket

    def entry(self, ticket, when, kind, by=None, **fields):
        """One timeline entry written at a chosen moment."""
        written = IncidentUpdate.objects.create(incident=ticket, author=by or self.ann, update_type=kind, body="b", **fields)
        IncidentUpdate.objects.filter(pk=written.pk).update(created_at=when)

    def moved(self, ticket, new_status, when, by=None):
        """A solver moves the ticket with the normal buttons."""
        self.entry(ticket, when, "status_change", by, new_status=new_status)
        Incident.objects.filter(pk=ticket.pk).update(status=new_status)

    def names_and_counts(self, listed, period):
        return [(row["name"], row["count"]) for row in listed[period]["rows"]]


class InWordsTests(SimpleTestCase):
    def test_a_wait_is_said_the_way_a_person_says_it(self):
        cases = [
            (None, "Nothing to measure yet"),
            (timedelta(seconds=30), "Under 1 minute"),
            (timedelta(minutes=1), "1 minute"),
            (timedelta(minutes=4, seconds=59), "4 minutes"),
            (timedelta(minutes=60), "1 hour"),
            (timedelta(minutes=72), "1 hour 12 minutes"),
            (timedelta(hours=2), "2 hours"),
            (timedelta(days=1), "1 day"),
            (timedelta(days=2, hours=3, minutes=20), "2 days 3 hours"),
            (timedelta(days=1, minutes=40), "1 day"),
        ]
        for duration, words in cases:
            with self.subTest(duration=duration):
                self.assertEqual(in_words(duration), words)


class ThisMonthTests(AnalyticsCase):
    def test_the_month_starts_on_its_first_day_at_midnight_on_the_sites_clock(self):
        self.assertEqual(month_start(NOW), on(1, 0))
        self.assertEqual(month_start(on(1, 0, 0)), on(1, 0))
        self.assertEqual(month_start(on(30, 23, 59, month=11)), on(1, 0, month=11))

    def test_it_is_the_calendar_month_and_not_the_last_thirty_days(self):
        self.filed(on(25, month=11), "Three weeks ago")
        self.filed(on(1, 0, 5), "First minutes of the month")
        self.filed(on(16), "Yesterday")
        counted = totals(NOW)
        self.assertEqual((counted["tickets"], counted["tickets_this_month"]), (3, 2))

    def test_midnight_is_midnight_in_chicago_and_not_in_utc(self):
        # Ten minutes before midnight in Chicago is already the next day in UTC
        self.filed(on(30, 23, 50, month=11), "Still November here")
        self.filed(on(1, 0, 10), "December")
        self.assertEqual(totals(on(1, 0, 30))["tickets_this_month"], 1)


class TotalsTests(AnalyticsCase):
    def test_users_and_tickets_are_counted_with_the_removed_ones_apart(self):
        self.cy.is_active = False
        self.cy.save()
        self.filed(on(10))
        self.filed(on(20, month=10))
        self.filed(on(11), "Spam", is_deleted=True)
        # The campus has an administrator, a reporter, a lead and three solvers
        self.assertEqual(totals(NOW), {"users": 5, "removed_users": 1, "tickets": 2, "tickets_this_month": 1,
                                       "removed_tickets": 1})


class ResponseTimesTests(AnalyticsCase):
    def test_with_nothing_to_measure_there_is_no_time(self):
        self.filed(on(10))
        times = response_times(NOW)
        for measured in (times["acknowledge"], times["resolve"]):
            self.assertEqual(measured, {"this_month": None, "all_time": None, "tickets_this_month": 0,
                                        "tickets_all_time": 0})

    def test_acknowledged_is_the_first_time_a_solver_starts_work(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 12, 0))
        # Starting again after a reopen is not a second acknowledgement
        self.moved(ticket, "in_progress", on(10, 14, 0))
        acknowledge = response_times(NOW)["acknowledge"]
        self.assertEqual(acknowledge["this_month"], timedelta(minutes=4))
        self.assertEqual(acknowledge["tickets_this_month"], 1)

    def test_the_mean_is_taken_over_every_ticket_that_was_acknowledged(self):
        for wait in (4, 8, 12):
            ticket = self.filed(on(10, 9, 0), f"Waited {wait}")
            self.moved(ticket, "in_progress", on(10, 9, wait))
        self.filed(on(10, 9, 0), "Nobody has started this one")
        acknowledge = response_times(NOW)["acknowledge"]
        self.assertEqual((acknowledge["this_month"], acknowledge["tickets_this_month"]), (timedelta(minutes=8), 3))

    def test_resolved_is_the_last_resolution_of_a_ticket_that_is_finished(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 5))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 11, 30))
        self.moved(ticket, "in_progress", on(10, 12, 0))
        self.moved(ticket, "resolved", on(10, 13, 0))
        self.moved(ticket, "closed", on(10, 15, 0))
        resolve = response_times(NOW)["resolve"]
        self.assertEqual((resolve["this_month"], resolve["tickets_this_month"]), (timedelta(hours=3), 1))

    def test_a_ticket_reopened_and_still_being_worked_on_is_not_resolved(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 5))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 11, 30))
        self.moved(ticket, "in_progress", on(10, 12, 0))
        times = response_times(NOW)
        self.assertIsNone(times["resolve"]["this_month"])
        self.assertEqual(times["acknowledge"]["this_month"], timedelta(minutes=5))

    def test_a_time_belongs_to_the_month_it_happened_in(self):
        last_month = self.filed(on(20, 10, 0, month=11), "All in November")
        self.moved(last_month, "in_progress", on(20, 10, 10, month=11))
        self.moved(last_month, "resolved", on(20, 11, 0, month=11))
        across = self.filed(on(30, 23, 0, month=11), "Filed in November, handled in December")
        self.moved(across, "in_progress", on(1, 1, 0))
        self.moved(across, "resolved", on(1, 3, 0))
        times = response_times(NOW)
        self.assertEqual((times["acknowledge"]["this_month"], times["acknowledge"]["tickets_this_month"]),
                         (timedelta(hours=2), 1))
        self.assertEqual((times["acknowledge"]["all_time"], times["acknowledge"]["tickets_all_time"]),
                         (timedelta(minutes=65), 2))
        self.assertEqual((times["resolve"]["this_month"], times["resolve"]["all_time"]),
                         (timedelta(hours=4), timedelta(hours=2, minutes=30)))

    def test_an_override_is_not_a_solvers_work(self):
        forced = self.filed(on(10, 10, 0), "Forced")
        self.entry(forced, on(10, 10, 1), "override", self.admin, old_status="open", new_status="in_progress")
        self.entry(forced, on(10, 10, 2), "override", self.admin, old_status="in_progress", new_status="resolved")
        Incident.objects.filter(pk=forced.pk).update(status="resolved")
        worked = self.filed(on(10, 10, 0), "Worked")
        self.moved(worked, "in_progress", on(10, 10, 20))
        self.moved(worked, "resolved", on(10, 11, 0))
        times = response_times(NOW)
        self.assertEqual((times["acknowledge"]["this_month"], times["acknowledge"]["tickets_this_month"]),
                         (timedelta(minutes=20), 1))
        self.assertEqual((times["resolve"]["this_month"], times["resolve"]["tickets_this_month"]),
                         (timedelta(hours=1), 1))
        self.assertEqual(overrides(NOW), {"this_month": 2, "all_time": 2})
        self.assertEqual(self.names_and_counts(top_responders(NOW), "this_month"), [("Ann Ames", 1)])

    def test_overrides_are_counted_by_month(self):
        ticket = self.filed(on(20, month=11))
        self.entry(ticket, on(20, 13, month=11), "override", self.admin)
        self.entry(ticket, on(5), "override", self.lead)
        self.assertEqual(overrides(NOW), {"this_month": 1, "all_time": 2})

    def test_a_removed_ticket_is_left_out_of_everything(self):
        ticket = self.filed(on(10, 10, 0), priority="critical")
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.entry(ticket, on(10, 10, 2), "escalation", escalated_to_tier=2)
        self.entry(ticket, on(10, 10, 3), "override", self.admin)
        Incident.objects.filter(pk=ticket.pk).update(is_deleted=True)
        times = response_times(NOW)
        self.assertIsNone(times["acknowledge"]["all_time"])
        self.assertIsNone(times["resolve"]["all_time"])
        self.assertEqual(overrides(NOW), {"this_month": 0, "all_time": 0})
        self.assertEqual(escalations(NOW)["all_time"]["total"], 0)
        self.assertEqual(top_services(NOW)["all_time"]["rows"], [])
        self.assertEqual(top_responders(NOW)["all_time"]["rows"], [])
        self.assertEqual(tickets_by_severity(NOW)["all_time"]["total"], 0)


class TopServicesTests(AnalyticsCase):
    def with_tickets(self, name, this_month, earlier=0):
        service = Service.objects.create(name=name, owning_team=self.team)
        for _ in range(this_month):
            self.filed(on(10), service=service)
        for _ in range(earlier):
            self.filed(on(10, month=10), service=service)
        return service

    def filed(self, when, title="Leak", service=None, **fields):
        ticket = Incident.objects.create(title=title, description="d", service=service or self.service,
                                         reported_by=self.reporter, assigned_team=self.team, **fields)
        Incident.objects.filter(pk=ticket.pk).update(created_at=when)
        return ticket

    def test_services_are_ranked_by_tickets_with_names_in_order_on_a_tie(self):
        self.with_tickets("Wi-Fi", this_month=3, earlier=1)
        self.with_tickets("Printing", this_month=1, earlier=6)
        self.with_tickets("Taps", this_month=1)
        self.with_tickets("Unused", this_month=0)
        listed = top_services(NOW)
        self.assertEqual(self.names_and_counts(listed, "this_month"), [("Wi-Fi", 3), ("Printing", 1), ("Taps", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"), [("Printing", 7), ("Wi-Fi", 4), ("Taps", 1)])
        self.assertEqual((listed["this_month"]["total"], listed["all_time"]["total"]), (5, 12))

    def test_each_row_carries_its_share_and_the_length_of_its_bar(self):
        self.with_tickets("Wi-Fi", this_month=6)
        self.with_tickets("Printing", this_month=3)
        self.with_tickets("Taps", this_month=1)
        rows = top_services(NOW)["this_month"]["rows"]
        self.assertEqual([(row["percent_of_total"], row["bar_length"]) for row in rows], [(60, 100.0), (30, 50.0), (10, 16.7)])

    def test_the_list_stops_at_the_number_in_the_settings_but_its_total_does_not(self):
        longest = SETTINGS["analytics"]["rows_in_a_top_list"]
        for number in range(longest + 2):
            self.with_tickets(f"Service {number:02d}", this_month=number + 1)
        listed = top_services(NOW)["this_month"]
        self.assertEqual(len(listed["rows"]), longest)
        self.assertEqual(listed["rows"][0]["name"], f"Service {longest + 1:02d}")
        self.assertEqual(listed["total"], sum(range(1, longest + 3)))
        with mock.patch.object(analytics, "TOP_LIST_LENGTH", 3):
            self.assertEqual(len(top_services(NOW)["this_month"]["rows"]), 3)

    def test_a_removed_service_stays_in_the_list_and_is_marked(self):
        gone = self.with_tickets("Old fax line", this_month=2)
        gone.is_active = False
        gone.save()
        self.with_tickets("Wi-Fi", this_month=1)
        rows = top_services(NOW)["this_month"]["rows"]
        self.assertEqual([(row["name"], row["removed"]) for row in rows], [("Old fax line", True), ("Wi-Fi", False)])


class TopRespondersTests(AnalyticsCase):
    def resolved_by(self, solver, when, title="Leak"):
        ticket = self.filed(when - timedelta(hours=1), title)
        self.moved(ticket, "resolved", when, solver)
        return ticket

    def test_solvers_are_ranked_by_the_tickets_they_resolved(self):
        for number in range(3):
            self.resolved_by(self.bob, on(10), f"Bob {number}")
        self.resolved_by(self.ann, on(11))
        self.resolved_by(self.ann, on(11, month=10), "In October")
        self.resolved_by(self.cy, on(12, month=10), "Also in October")
        listed = top_responders(NOW)
        self.assertEqual(self.names_and_counts(listed, "this_month"), [("Bob Bell", 3), ("Ann Ames", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"), [("Bob Bell", 3), ("Ann Ames", 2), ("Cy Cole", 1)])

    def test_a_ticket_counts_once_for_a_solver_who_resolved_it_twice(self):
        ticket = self.resolved_by(self.ann, on(10, 10))
        self.moved(ticket, "open", on(10, 11))
        self.moved(ticket, "resolved", on(10, 12), self.ann)
        self.assertEqual(self.names_and_counts(top_responders(NOW), "this_month"), [("Ann Ames", 1)])

    def test_a_removed_solver_stays_in_the_list_and_is_marked(self):
        self.resolved_by(self.cy, on(10))
        self.cy.is_active = False
        self.cy.save()
        self.assertEqual([(row["name"], row["removed"]) for row in top_responders(NOW)["this_month"]["rows"]],
                         [("Cy Cole", True)])

    def test_a_solver_with_no_name_is_listed_by_email(self):
        self.ann.first_name = self.ann.last_name = ""
        self.ann.save()
        self.resolved_by(self.ann, on(10))
        self.assertEqual(self.names_and_counts(top_responders(NOW), "this_month"), [("ann@x.com", 1)])


class SeverityTests(AnalyticsCase):
    def test_all_four_are_listed_most_urgent_first_even_at_zero(self):
        for severity, how_many in (("critical", 1), ("medium", 3)):
            for _ in range(how_many):
                self.filed(on(10), priority=severity)
        self.filed(on(10, month=10), priority="low")
        listed = tickets_by_severity(NOW)
        self.assertEqual(self.names_and_counts(listed, "this_month"),
                         [("Critical", 1), ("High", 0), ("Medium", 3), ("Low", 0)])
        self.assertEqual(self.names_and_counts(listed, "all_time"),
                         [("Critical", 1), ("High", 0), ("Medium", 3), ("Low", 1)])
        self.assertEqual([row["bar_length"] for row in listed["this_month"]["rows"]], [33.3, 0.0, 100.0, 0.0])
        self.assertEqual((listed["this_month"]["total"], listed["all_time"]["total"]), (4, 5))

    def test_with_no_tickets_every_severity_is_zero(self):
        listed = tickets_by_severity(NOW)["this_month"]
        self.assertEqual((listed["total"], [row["count"] for row in listed["rows"]]), (0, [0, 0, 0, 0]))


class EscalationTests(AnalyticsCase):
    def test_escalations_are_counted_by_tier_with_the_ones_that_ran_out_last(self):
        ticket = self.filed(on(5))
        for tier in (2, 2, 3, None):
            self.entry(ticket, on(10), "escalation", escalated_to_tier=tier)
        self.entry(ticket, on(10, month=11), "escalation", escalated_to_tier=3)
        self.entry(ticket, on(11, month=11), "escalation", escalated_to_tier=4)
        listed = escalations(NOW)
        self.assertEqual(self.names_and_counts(listed, "this_month"),
                         [("Tier 2", 2), ("Tier 3", 1), ("Tier 4", 0), ("No tier left", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"),
                         [("Tier 2", 2), ("Tier 3", 2), ("Tier 4", 1), ("No tier left", 1)])
        self.assertEqual((listed["this_month"]["total"], listed["all_time"]["total"]), (4, 6))

    def test_other_timeline_entries_are_not_escalations(self):
        ticket = self.filed(on(5))
        self.entry(ticket, on(10), "assignment")
        self.entry(ticket, on(10), "reassignment")
        self.assertEqual(escalations(NOW)["all_time"], {"rows": [], "total": 0})


class EverythingTests(AnalyticsCase):
    def test_the_page_gets_every_number_with_the_times_in_words(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 12))
        numbers = everything(NOW)
        self.assertEqual((numbers["month_name"], numbers["month_started"]), ("December 2026", on(1, 0)))
        self.assertEqual(numbers["response_times"]["acknowledge"]["this_month_in_words"], "4 minutes")
        self.assertEqual(numbers["response_times"]["resolve"]["all_time_in_words"], "1 hour 12 minutes")
        self.assertEqual(sorted(numbers), ["escalations", "month_name", "month_started", "overrides", "response_times",
                                           "rows_in_a_top_list", "severity", "top_responders", "top_services", "totals"])

    def test_more_tickets_cost_no_more_queries(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                everything(NOW)
            return len(captured)
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 4))
        with_one = queries()
        for number in range(25):
            ticket = self.filed(on(10, 10, 0), f"Leak {number}")
            self.moved(ticket, "in_progress", on(10, 10, 4))
            self.moved(ticket, "resolved", on(10, 11, 0))
        self.assertEqual(queries(), with_one)
        self.assertLessEqual(with_one, 8)


class TheTabTests(AnalyticsCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_the_console_has_the_tab_and_it_carries_no_count(self):
        page = self.client.get("/console/?tab=analytics")
        self.assertEqual(page.context["open_tab"], "analytics")
        tab = next(tab for tab in page.context["tabs"] if tab["key"] == "analytics")
        self.assertEqual((tab["label"], tab["count"]), ("Analytics", None))
        self.assertContains(page, 'id="tab-analytics"')
        for heading in ("Mean time to acknowledge", "Mean time to resolve", "Tickets filed", "Escalations",
                        "Tickets by severity", "Escalations by tier", "Top services", "Top responders",
                        "How these are counted", f"{timezone.localtime():%B %Y}"):
            self.assertContains(page, heading)

    def test_with_no_tickets_it_says_so_in_words(self):
        page = self.client.get("/console/?tab=analytics")
        for sentence in ("Nothing to measure yet", "No tickets were filed this month.", "No ticket escalated this month.",
                         "No solver resolved a ticket this month.", "No tickets have been filed yet."):
            self.assertContains(page, sentence)

    def test_it_shows_the_numbers_the_calculations_give(self):
        now = timezone.now()
        gone = Service.objects.create(name="Old fax line", owning_team=self.team, is_active=False)
        for number in range(3):
            ticket = self.filed(now - timedelta(minutes=90), f"Leak {number}", priority="high")
            self.moved(ticket, "in_progress", now - timedelta(minutes=80), self.bob)
            self.moved(ticket, "resolved", now - timedelta(minutes=30), self.bob)
        old = Incident.objects.create(title="Fax", description="d", service=gone, reported_by=self.reporter,
                                      assigned_team=self.team)
        self.entry(old, now, "escalation", escalated_to_tier=2)
        self.entry(old, now, "override", self.admin)
        page = self.client.get("/console/?tab=analytics")
        numbers = page.context["analytics"]
        self.assertEqual(numbers["totals"]["tickets"], 4)
        self.assertEqual(numbers["response_times"]["acknowledge"]["all_time"], timedelta(minutes=10))
        self.assertEqual(numbers["response_times"]["resolve"]["all_time"], timedelta(hours=1))
        for shown in ("10 minutes", "1 hour", "Bob Bell", "Pipes", "Old fax line", '<span class="bar-removed">removed</span>',
                      "Tier 2", "75% of every ticket filed", "100% of every ticket a solver resolved"):
            self.assertContains(page, shown)
        self.assertContains(page, "in all.")

    def test_both_periods_are_on_the_page_and_the_two_controls_switch_them(self):
        page = self.client.get("/console/?tab=analytics")
        for control in ('id="analytics-month"', 'id="analytics-all"', 'id="analytics-charts"'):
            self.assertContains(page, control)
        self.assertContains(page, '<div class="bars for-month">', count=4)
        self.assertContains(page, '<div class="bars for-all">', count=4)

    def test_only_an_administrator_sees_it(self):
        for user in (self.lead, self.ann, self.reporter):
            self.client.force_login(user)
            self.assertEqual(self.client.get("/console/?tab=analytics").status_code, 404)
