"""The numbers on the Analytics tab: what each one counts, what it leaves out, and what the tab shows."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from ops import analytics
from ops.analytics import (all_time, escalations, everything, in_parts, in_words, month_start, months_to_choose, overrides,
                           period_for, response_times, this_month, tickets_by_severity, tickets_over_time, top_responders,
                           top_services, totals)
from ops.json_settings import SETTINGS
from ops.models import Incident, IncidentUpdate, Service
from ops.tests.helpers import Campus

CHICAGO = ZoneInfo("America/Chicago")
# The moment every calculation below is asked for: the middle of December
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=CHICAGO)
# The month that moment falls in, which is "this month" in every test
DECEMBER = this_month(NOW)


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

    def test_the_page_prints_it_as_large_numbers_with_small_units(self):
        self.assertEqual(in_parts(None), [])
        self.assertEqual(in_parts(timedelta(seconds=30)), [("Under 1", "minute")])
        self.assertEqual(in_parts(timedelta(minutes=1)), [("1", "minute")])
        self.assertEqual(in_parts(timedelta(minutes=72)), [("1", "hour"), ("12", "minutes")])
        self.assertEqual(in_parts(timedelta(days=2, hours=3, minutes=20)), [("2", "days"), ("3", "hours")])


class ThisMonthTests(AnalyticsCase):
    def test_the_month_starts_on_its_first_day_at_midnight_on_the_sites_clock(self):
        self.assertEqual(month_start(NOW), on(1, 0))
        self.assertEqual(month_start(on(1, 0, 0)), on(1, 0))
        self.assertEqual(month_start(on(30, 23, 59, month=11)), on(1, 0, month=11))

    def test_it_is_the_calendar_month_and_not_the_last_thirty_days(self):
        self.filed(on(25, month=11), "Three weeks ago")
        self.filed(on(1, 0, 5), "First minutes of the month")
        self.filed(on(16), "Yesterday")
        counted = totals(DECEMBER)
        self.assertEqual((counted["tickets"], counted["tickets_in_period"]), (3, 2))

    def test_midnight_is_midnight_in_chicago_and_not_in_utc(self):
        # Ten minutes before midnight in Chicago is already the next day in UTC
        self.filed(on(30, 23, 50, month=11), "Still November here")
        self.filed(on(1, 0, 10), "December")
        self.assertEqual(totals(this_month(on(1, 0, 30)))["tickets_in_period"], 1)


class TotalsTests(AnalyticsCase):
    def test_users_and_tickets_are_counted_with_the_removed_ones_apart(self):
        self.cy.is_active = False
        self.cy.save()
        self.filed(on(10))
        self.filed(on(20, month=10))
        self.filed(on(11), "Spam", is_deleted=True)
        # The campus has an administrator, a reporter, a lead and three solvers. The removed one is still registered.
        self.assertEqual(totals(DECEMBER), {"registered_users": 6, "removed_users": 1, "tickets": 2,
                                            "tickets_in_period": 1, "removed_tickets": 1})


class ResponseTimesTests(AnalyticsCase):
    def test_with_nothing_to_measure_there_is_no_time(self):
        self.filed(on(10))
        times = response_times(DECEMBER)
        for measured in (times["acknowledge"], times["resolve"]):
            self.assertEqual(measured, {"in_period": None, "all_time": None, "tickets_in_period": 0,
                                        "tickets_all_time": 0})

    def test_acknowledged_is_the_first_time_a_solver_starts_work(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 12, 0))
        # Starting again after a reopen is not a second acknowledgement
        self.moved(ticket, "in_progress", on(10, 14, 0))
        acknowledge = response_times(DECEMBER)["acknowledge"]
        self.assertEqual(acknowledge["in_period"], timedelta(minutes=4))
        self.assertEqual(acknowledge["tickets_in_period"], 1)

    def test_the_mean_is_taken_over_every_ticket_that_was_acknowledged(self):
        for wait in (4, 8, 12):
            ticket = self.filed(on(10, 9, 0), f"Waited {wait}")
            self.moved(ticket, "in_progress", on(10, 9, wait))
        self.filed(on(10, 9, 0), "Nobody has started this one")
        acknowledge = response_times(DECEMBER)["acknowledge"]
        self.assertEqual((acknowledge["in_period"], acknowledge["tickets_in_period"]), (timedelta(minutes=8), 3))

    def test_resolved_is_the_last_resolution_of_a_ticket_that_is_finished(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 5))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 11, 30))
        self.moved(ticket, "in_progress", on(10, 12, 0))
        self.moved(ticket, "resolved", on(10, 13, 0))
        self.moved(ticket, "closed", on(10, 15, 0))
        resolve = response_times(DECEMBER)["resolve"]
        self.assertEqual((resolve["in_period"], resolve["tickets_in_period"]), (timedelta(hours=3), 1))

    def test_a_ticket_reopened_and_still_being_worked_on_is_not_resolved(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 5))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.moved(ticket, "open", on(10, 11, 30))
        self.moved(ticket, "in_progress", on(10, 12, 0))
        times = response_times(DECEMBER)
        self.assertIsNone(times["resolve"]["in_period"])
        self.assertEqual(times["acknowledge"]["in_period"], timedelta(minutes=5))

    def test_a_time_belongs_to_the_month_it_happened_in(self):
        last_month = self.filed(on(20, 10, 0, month=11), "All in November")
        self.moved(last_month, "in_progress", on(20, 10, 10, month=11))
        self.moved(last_month, "resolved", on(20, 11, 0, month=11))
        across = self.filed(on(30, 23, 0, month=11), "Filed in November, handled in December")
        self.moved(across, "in_progress", on(1, 1, 0))
        self.moved(across, "resolved", on(1, 3, 0))
        times = response_times(DECEMBER)
        self.assertEqual((times["acknowledge"]["in_period"], times["acknowledge"]["tickets_in_period"]),
                         (timedelta(hours=2), 1))
        self.assertEqual((times["acknowledge"]["all_time"], times["acknowledge"]["tickets_all_time"]),
                         (timedelta(minutes=65), 2))
        self.assertEqual((times["resolve"]["in_period"], times["resolve"]["all_time"]),
                         (timedelta(hours=4), timedelta(hours=2, minutes=30)))

    def test_an_override_is_not_a_solvers_work(self):
        forced = self.filed(on(10, 10, 0), "Forced")
        self.entry(forced, on(10, 10, 1), "override", self.admin, old_status="open", new_status="in_progress")
        self.entry(forced, on(10, 10, 2), "override", self.admin, old_status="in_progress", new_status="resolved")
        Incident.objects.filter(pk=forced.pk).update(status="resolved")
        worked = self.filed(on(10, 10, 0), "Worked")
        self.moved(worked, "in_progress", on(10, 10, 20))
        self.moved(worked, "resolved", on(10, 11, 0))
        times = response_times(DECEMBER)
        self.assertEqual((times["acknowledge"]["in_period"], times["acknowledge"]["tickets_in_period"]),
                         (timedelta(minutes=20), 1))
        self.assertEqual((times["resolve"]["in_period"], times["resolve"]["tickets_in_period"]),
                         (timedelta(hours=1), 1))
        self.assertEqual(overrides(DECEMBER), {"in_period": 2, "all_time": 2})
        self.assertEqual(self.names_and_counts(top_responders(DECEMBER), "in_period"), [("Ann Ames", 1)])

    def test_overrides_are_counted_by_month(self):
        ticket = self.filed(on(20, month=11))
        self.entry(ticket, on(20, 13, month=11), "override", self.admin)
        self.entry(ticket, on(5), "override", self.lead)
        self.assertEqual(overrides(DECEMBER), {"in_period": 1, "all_time": 2})

    def test_a_removed_ticket_is_left_out_of_everything(self):
        ticket = self.filed(on(10, 10, 0), priority="critical")
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 0))
        self.entry(ticket, on(10, 10, 2), "escalation", escalated_to_tier=2)
        self.entry(ticket, on(10, 10, 3), "override", self.admin)
        Incident.objects.filter(pk=ticket.pk).update(is_deleted=True)
        times = response_times(DECEMBER)
        self.assertIsNone(times["acknowledge"]["all_time"])
        self.assertIsNone(times["resolve"]["all_time"])
        self.assertEqual(overrides(DECEMBER), {"in_period": 0, "all_time": 0})
        self.assertEqual(escalations(DECEMBER)["all_time"]["total"], 0)
        self.assertEqual(top_services(DECEMBER)["all_time"]["rows"], [])
        self.assertEqual(top_responders(DECEMBER)["all_time"]["rows"], [])
        self.assertEqual(tickets_by_severity(DECEMBER)["all_time"]["total"], 0)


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
        listed = top_services(DECEMBER)
        self.assertEqual(self.names_and_counts(listed, "in_period"), [("Wi-Fi", 3), ("Printing", 1), ("Taps", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"), [("Printing", 7), ("Wi-Fi", 4), ("Taps", 1)])
        self.assertEqual((listed["in_period"]["total"], listed["all_time"]["total"]), (5, 12))

    def test_each_row_carries_its_share_and_the_length_of_its_bar(self):
        self.with_tickets("Wi-Fi", this_month=6)
        self.with_tickets("Printing", this_month=3)
        self.with_tickets("Taps", this_month=1)
        rows = top_services(DECEMBER)["in_period"]["rows"]
        self.assertEqual([(row["percent_of_total"], row["bar_length"]) for row in rows], [(60, 100.0), (30, 50.0), (10, 16.7)])

    def test_the_list_stops_at_the_number_in_the_settings_but_its_total_does_not(self):
        longest = SETTINGS["analytics"]["rows_in_a_top_list"]
        for number in range(longest + 2):
            self.with_tickets(f"Service {number:02d}", this_month=number + 1)
        listed = top_services(DECEMBER)["in_period"]
        self.assertEqual(len(listed["rows"]), longest)
        self.assertEqual(listed["rows"][0]["name"], f"Service {longest + 1:02d}")
        self.assertEqual(listed["total"], sum(range(1, longest + 3)))
        with mock.patch.object(analytics, "TOP_LIST_LENGTH", 3):
            self.assertEqual(len(top_services(DECEMBER)["in_period"]["rows"]), 3)

    def test_a_removed_service_stays_in_the_list_and_is_marked(self):
        gone = self.with_tickets("Old fax line", this_month=2)
        gone.is_active = False
        gone.save()
        self.with_tickets("Wi-Fi", this_month=1)
        rows = top_services(DECEMBER)["in_period"]["rows"]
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
        listed = top_responders(DECEMBER)
        self.assertEqual(self.names_and_counts(listed, "in_period"), [("Bob Bell", 3), ("Ann Ames", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"), [("Bob Bell", 3), ("Ann Ames", 2), ("Cy Cole", 1)])

    def test_a_ticket_counts_once_for_a_solver_who_resolved_it_twice(self):
        ticket = self.resolved_by(self.ann, on(10, 10))
        self.moved(ticket, "open", on(10, 11))
        self.moved(ticket, "resolved", on(10, 12), self.ann)
        self.assertEqual(self.names_and_counts(top_responders(DECEMBER), "in_period"), [("Ann Ames", 1)])

    def test_a_removed_solver_stays_in_the_list_and_is_marked(self):
        self.resolved_by(self.cy, on(10))
        self.cy.is_active = False
        self.cy.save()
        self.assertEqual([(row["name"], row["removed"]) for row in top_responders(DECEMBER)["in_period"]["rows"]],
                         [("Cy Cole", True)])

    def test_a_solver_with_no_name_is_listed_by_email(self):
        self.ann.first_name = self.ann.last_name = ""
        self.ann.save()
        self.resolved_by(self.ann, on(10))
        self.assertEqual(self.names_and_counts(top_responders(DECEMBER), "in_period"), [("ann@x.com", 1)])


class SeverityTests(AnalyticsCase):
    def test_all_four_are_listed_most_urgent_first_even_at_zero(self):
        for severity, how_many in (("critical", 1), ("medium", 3)):
            for _ in range(how_many):
                self.filed(on(10), priority=severity)
        self.filed(on(10, month=10), priority="low")
        listed = tickets_by_severity(DECEMBER)
        self.assertEqual(self.names_and_counts(listed, "in_period"),
                         [("Critical", 1), ("High", 0), ("Medium", 3), ("Low", 0)])
        self.assertEqual(self.names_and_counts(listed, "all_time"),
                         [("Critical", 1), ("High", 0), ("Medium", 3), ("Low", 1)])
        self.assertEqual([row["bar_length"] for row in listed["in_period"]["rows"]], [33.3, 0.0, 100.0, 0.0])
        self.assertEqual((listed["in_period"]["total"], listed["all_time"]["total"]), (4, 5))

    def test_with_no_tickets_every_severity_is_zero(self):
        listed = tickets_by_severity(DECEMBER)["in_period"]
        self.assertEqual((listed["total"], [row["count"] for row in listed["rows"]]), (0, [0, 0, 0, 0]))


class EscalationTests(AnalyticsCase):
    def test_escalations_are_counted_by_tier_with_the_ones_that_ran_out_last(self):
        ticket = self.filed(on(5))
        for tier in (2, 2, 3, None):
            self.entry(ticket, on(10), "escalation", escalated_to_tier=tier)
        self.entry(ticket, on(10, month=11), "escalation", escalated_to_tier=3)
        self.entry(ticket, on(11, month=11), "escalation", escalated_to_tier=4)
        listed = escalations(DECEMBER)
        self.assertEqual(self.names_and_counts(listed, "in_period"),
                         [("Tier 2", 2), ("Tier 3", 1), ("Tier 4", 0), ("No tier left", 1)])
        self.assertEqual(self.names_and_counts(listed, "all_time"),
                         [("Tier 2", 2), ("Tier 3", 2), ("Tier 4", 1), ("No tier left", 1)])
        self.assertEqual((listed["in_period"]["total"], listed["all_time"]["total"]), (4, 6))

    def test_other_timeline_entries_are_not_escalations(self):
        ticket = self.filed(on(5))
        self.entry(ticket, on(10), "assignment")
        self.entry(ticket, on(10), "reassignment")
        self.assertEqual(escalations(DECEMBER)["all_time"], {"rows": [], "total": 0})


class PeriodTests(AnalyticsCase):
    def test_the_months_to_choose_run_from_the_first_ticket_to_this_month_newest_first(self):
        self.assertEqual([month.value for month in months_to_choose(NOW)], ["2026-12"])
        self.filed(on(14, month=9), "The first ticket ever")
        months = months_to_choose(NOW)
        self.assertEqual([month.value for month in months], ["2026-12", "2026-11", "2026-10", "2026-09"])
        self.assertEqual([month.name for month in months][:2], ["December 2026", "November 2026"])
        self.assertEqual([month.is_this_month for month in months], [True, False, False, False])

    def test_a_month_runs_from_its_first_midnight_to_the_next_months(self):
        self.filed(on(14, month=9))
        november = period_for("2026-11", NOW)
        self.assertEqual((november.start, november.end), (on(1, 0, month=11), on(1, 0)))
        self.assertTrue(november.holds(on(30, 23, 59, month=11)))
        self.assertFalse(november.holds(on(1, 0)))
        self.assertFalse(november.holds(on(31, 23, 59, month=10)))
        self.assertFalse(november.is_this_month)
        self.assertFalse(november.is_all_time)

    def test_the_year_turns_over_after_december(self):
        january = this_month(datetime(2027, 1, 9, 12, 0, tzinfo=CHICAGO))
        self.assertEqual(DECEMBER.end, january.start)
        self.assertEqual((january.value, january.name), ("2027-01", "January 2027"))

    def test_the_address_picks_the_period_and_nonsense_means_this_month(self):
        self.filed(on(14, month=10))
        self.assertTrue(period_for("all", NOW).is_all_time)
        self.assertEqual(period_for("2026-10", NOW).name, "October 2026")
        for nonsense in (None, "", "next", "2026-13", "2026-1", "2026-09", "2027-03", "all time", "2026-11; drop"):
            with self.subTest(asked=nonsense):
                self.assertTrue(period_for(nonsense, NOW).is_this_month)

    def test_every_number_follows_the_chosen_month(self):
        last_month = self.filed(on(20, 10, 0, month=11), "November", priority="critical")
        self.moved(last_month, "in_progress", on(20, 10, 10, month=11), self.bob)
        self.moved(last_month, "resolved", on(20, 12, 0, month=11), self.bob)
        self.entry(last_month, on(20, 10, 5, month=11), "escalation", escalated_to_tier=2)
        self.entry(last_month, on(21, month=11), "override", self.admin)
        this = self.filed(on(10, 10, 0), "December")
        self.moved(this, "in_progress", on(10, 10, 30))
        november = period_for("2026-11", NOW)
        self.assertEqual(totals(november)["tickets_in_period"], 1)
        times = response_times(november)
        self.assertEqual((times["acknowledge"]["in_period"], times["acknowledge"]["all_time"]),
                         (timedelta(minutes=10), timedelta(minutes=20)))
        self.assertEqual(times["resolve"]["in_period"], timedelta(hours=2))
        self.assertEqual(overrides(november), {"in_period": 1, "all_time": 1})
        self.assertEqual(escalations(november)["in_period"]["total"], 1)
        self.assertEqual(self.names_and_counts(top_responders(november), "in_period"), [("Bob Bell", 1)])
        self.assertEqual(self.names_and_counts(tickets_by_severity(november), "in_period")[0], ("Critical", 1))
        self.assertEqual(top_responders(DECEMBER)["in_period"]["rows"], [])

    def test_all_time_as_the_period_counts_everything(self):
        self.filed(on(20, month=10))
        self.filed(on(10))
        everywhere = all_time()
        counted = totals(everywhere)
        self.assertEqual((counted["tickets_in_period"], counted["tickets"]), (2, 2))
        self.assertEqual(top_services(everywhere)["in_period"], top_services(everywhere)["all_time"])


class OverTimeTests(AnalyticsCase):
    def counts(self, period, now=NOW):
        return [(column["label"], column["count"]) for column in tickets_over_time(period, now)["columns"]]

    def test_this_month_has_a_column_for_every_day_with_the_days_to_come_marked(self):
        for day, how_many in ((1, 2), (3, 1), (17, 4)):
            for _ in range(how_many):
                self.filed(on(day))
        over_time = tickets_over_time(DECEMBER, NOW)
        self.assertEqual(len(over_time["columns"]), 31)
        # Today is the 17th: it is drawn, and the 18th to the 31st are still to come
        self.assertEqual([column["is_ahead"] for column in over_time["columns"]], [False] * 17 + [True] * 14)
        self.assertEqual({column["count"] for column in over_time["columns"][17:]}, {0})
        self.assertEqual(self.counts(DECEMBER)[:4], [("1", 2), ("2", 0), ("3", 1), ("4", 0)])
        self.assertEqual((over_time["total"], over_time["highest"], over_time["by"]), (7, 4, "day"))
        today = over_time["columns"][16]
        self.assertEqual((today["name"], today["count"], today["height"], today["is_highest"]), ("December 17", 4, 100.0, True))
        self.assertEqual((over_time["columns"][0]["height"], over_time["columns"][0]["is_highest"]), (50.0, False))

    def test_a_month_that_is_over_has_all_of_its_days(self):
        self.filed(on(30, 23, 50, month=11), "Last minutes of November")
        self.filed(on(1, 0, 10), "First minutes of December")
        november = period_for("2026-11", NOW)
        columns = tickets_over_time(november, NOW)["columns"]
        self.assertEqual((len(columns), columns[-1]["name"], columns[-1]["count"]), (30, "November 30", 1))
        self.assertFalse(any(column["is_ahead"] for column in columns))
        self.assertEqual(sum(column["count"] for column in columns), 1)

    def test_all_time_has_a_column_for_every_month_the_quiet_ones_too(self):
        self.filed(on(14, month=9))
        self.filed(on(2, month=11))
        self.filed(on(20, month=11))
        self.filed(on(5))
        over_time = tickets_over_time(all_time(), NOW)
        self.assertEqual(self.counts(all_time()), [("Sep", 1), ("Oct", 0), ("Nov", 2), ("Dec", 1)])
        self.assertEqual((over_time["by"], over_time["columns"][1]["name"]), ("month", "October 2026"))

    def test_removed_tickets_and_an_empty_month_draw_nothing(self):
        self.filed(on(5), is_deleted=True)
        over_time = tickets_over_time(DECEMBER, NOW)
        self.assertEqual((over_time["total"], over_time["highest"]), (0, 0))
        self.assertEqual({column["height"] for column in over_time["columns"]}, {0.0})
        self.assertFalse(any(column["is_highest"] for column in over_time["columns"]))


class EverythingTests(AnalyticsCase):
    def test_the_page_gets_every_number_with_the_times_ready_to_print(self):
        ticket = self.filed(on(10, 10, 0))
        self.moved(ticket, "in_progress", on(10, 10, 4))
        self.moved(ticket, "resolved", on(10, 11, 12))
        numbers = everything(NOW)
        self.assertEqual((numbers["period"].name, numbers["period"].start), ("December 2026", on(1, 0)))
        self.assertEqual(numbers["response_times"]["acknowledge"]["in_period_in_words"], "4 minutes")
        self.assertEqual(numbers["response_times"]["acknowledge"]["in_period_in_parts"], [("4", "minutes")])
        self.assertEqual(numbers["response_times"]["resolve"]["all_time_in_parts"], [("1", "hour"), ("12", "minutes")])
        self.assertEqual(sorted(numbers), ["escalations", "filed_with_a_photo", "months", "newer_month", "older_month",
                                           "over_time", "overrides", "period", "phrases", "response_times",
                                           "rows_in_a_top_list", "severity", "top_responders", "top_services", "totals"])

    def test_the_arrows_point_at_the_months_on_either_side(self):
        self.filed(on(14, month=10))
        newest = everything(NOW)
        self.assertEqual((newest["newer_month"], newest["older_month"].value), (None, "2026-11"))
        middle = everything(NOW, "2026-11")
        self.assertEqual((middle["newer_month"].value, middle["older_month"].value), ("2026-12", "2026-10"))
        oldest = everything(NOW, "2026-10")
        self.assertEqual((oldest["newer_month"].value, oldest["older_month"]), ("2026-11", None))
        whole = everything(NOW, "all")
        self.assertEqual((whole["newer_month"], whole["older_month"], whole["period"].name), (None, None, "All time"))

    def test_the_sentences_name_the_period(self):
        self.filed(on(14, month=10))
        self.assertEqual(everything(NOW)["phrases"]["span"], "From December 1 until now.")
        self.assertEqual(everything(NOW)["phrases"]["no_tickets"], "No tickets were filed this month.")
        self.assertEqual(everything(NOW, "2026-11")["phrases"]["span"], "The whole of November 2026.")
        self.assertEqual(everything(NOW, "2026-11")["phrases"]["no_escalations"], "No ticket escalated in November 2026.")
        self.assertEqual(everything(NOW, "all")["phrases"]["of_tickets"], "every ticket filed")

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
        self.assertLessEqual(with_one, 11)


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
                        "Registered users", "Overrides", "Tickets filed each day", "Tickets by severity",
                        "Escalations by tier", "Top services", "Top responders", f"{timezone.localtime():%B %Y}"):
            self.assertContains(page, heading)
        self.assertNotContains(page, "How these are counted")

    def test_it_shows_everything_the_assignment_asks_for(self):
        now = timezone.now()
        gone = Service.objects.create(name="Old fax line", owning_team=self.team, is_active=False)
        self.cy.is_active = False
        self.cy.save()
        for number in range(3):
            ticket = self.filed(now - timedelta(minutes=90), f"Leak {number}", priority="high")
            self.moved(ticket, "in_progress", now - timedelta(minutes=80), self.cy)
            self.moved(ticket, "resolved", now - timedelta(minutes=30), self.cy)
        old = Incident.objects.create(title="Fax", description="d", service=gone, reported_by=self.reporter,
                                      assigned_team=self.team)
        self.entry(old, now, "escalation", escalated_to_tier=2)
        self.entry(old, now, "override", self.admin)
        page = self.client.get("/console/?tab=analytics&month=all")
        numbers = page.context["analytics"]
        # All-time registered users and tickets, with the removed solver still a registered user
        self.assertEqual((numbers["totals"]["registered_users"], numbers["totals"]["removed_users"]), (6, 1))
        self.assertEqual(numbers["totals"]["tickets"], 4)
        self.assertEqual(numbers["response_times"]["acknowledge"]["all_time"], timedelta(minutes=10))
        self.assertEqual(numbers["response_times"]["resolve"]["all_time"], timedelta(hours=1))
        for shown in ('<span class="tile-number">10</span> <span class="tile-unit">minutes</span>',
                      '<span class="tile-number">1</span> <span class="tile-unit">hour</span>',
                      '<span class="tile-number">6</span>', "1 of them was removed and still counts",
                      "Cy Cole", "Pipes", "Old fax line", '<span class="bar-removed">removed</span>', "Tier 2",
                      "75% of every ticket filed", "100% of every ticket a solver resolved",
                      'class="bar-row is-high"', "Left out of both times and the top responders"):
            self.assertContains(page, shown)

    def test_with_no_tickets_it_says_so_in_words(self):
        page = self.client.get("/console/?tab=analytics")
        for sentence in ("Nothing to measure yet", "No tickets were filed this month.", "No ticket escalated this month.",
                         "No solver resolved a ticket this month.", "Nobody has been removed", "Every ticket is counted"):
            self.assertContains(page, sentence)

    def test_the_month_picker_lists_the_months_and_marks_the_one_shown(self):
        Incident.objects.filter(pk=self.ticket("Old one").pk).update(created_at=timezone.now() - timedelta(days=70))
        months = months_to_choose()
        page = self.client.get(f"/console/?tab=analytics&month={months[1].value}")
        self.assertEqual(page.context["open_tab"], "analytics")
        self.assertEqual(page.context["analytics"]["period"].value, months[1].value)
        self.assertContains(page, f'<option value="{months[1].value}" selected>{months[1].name}</option>', html=True)
        self.assertContains(page, f"{months[0].name}, this month")
        self.assertContains(page, '<option value="all">All time</option>', html=True)
        self.assertContains(page, f"The whole of {months[1].name}.")
        # The two arrows lead to the months on either side, and the quick links to this month and all time
        self.assertContains(page, f'href="?tab=analytics&amp;month={months[0].value}"')
        self.assertContains(page, f'href="?tab=analytics&amp;month={months[2].value}"')
        self.assertContains(page, 'href="?tab=analytics"')
        self.assertContains(page, 'href="?tab=analytics&amp;month=all"')
        self.assertContains(page, '<input type="hidden" name="tab" value="analytics">', html=True)

    def test_this_month_and_all_time_are_one_click_away_and_say_which_is_shown(self):
        this = self.client.get("/console/?tab=analytics")
        self.assertContains(this, '<a class="analytics-jump is-on" href="?tab=analytics" aria-current="true">This month</a>',
                            html=True)
        self.assertContains(this, "All time:")
        whole = self.client.get("/console/?tab=analytics&month=all")
        self.assertContains(whole, 'aria-current="true">All time</a>')
        self.assertContains(whole, "Every ticket ever filed.")
        self.assertContains(whole, "Tickets filed each month")
        # With all time shown, a second all-time figure under each number would only repeat it
        self.assertNotContains(whole, "All time:")

    def test_a_month_that_makes_no_sense_shows_this_month(self):
        for asked in ("2019-01", "nonsense", "2026-13", "<script>"):
            page = self.client.get("/console/", {"tab": "analytics", "month": asked})
            self.assertTrue(page.context["analytics"]["period"].is_this_month)
            self.assertNotContains(page, "<script>alert")

    def test_the_charts_switch_is_there_and_each_chart_is_on_the_page_once(self):
        self.ticket("One to draw")
        page = self.client.get("/console/?tab=analytics")
        self.assertContains(page, 'id="analytics-charts"')
        self.assertContains(page, '<ol class="columns"', count=1)
        self.assertContains(page, '<ol class="bar-list">', count=2)
        self.assertContains(page, 'class="column is-highest"', count=1)

    def test_only_an_administrator_sees_it(self):
        for user in (self.lead, self.ann, self.reporter):
            self.client.force_login(user)
            self.assertEqual(self.client.get("/console/?tab=analytics").status_code, 404)
