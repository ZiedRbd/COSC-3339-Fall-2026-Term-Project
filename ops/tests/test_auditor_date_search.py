"""An auditor narrows the incident list to the tickets filed between two days."""
from datetime import datetime, time, timedelta

from django.utils import timezone

from ops.models import Incident
from ops.tests.helpers import Campus

LIST = "/incidents/list"


class AuditorDateSearchTests(Campus):
    def setUp(self):
        super().setUp()
        self.auditor = self.person("aud@x.com", "Audie", "Tor", "auditor")
        self.today = timezone.localdate()
        # One ticket filed on each of the last five days, at noon on the site's own clock
        self.filed = {}
        for days_ago in range(5):
            day = self.today - timedelta(days=days_ago)
            self.filed[days_ago] = self.ticket_at(f"Filed {days_ago} days ago", day, time(12, 0))
        self.client.force_login(self.auditor)

    def ticket_at(self, title, day, clock):
        ticket = self.ticket(title)
        Incident.objects.filter(pk=ticket.pk).update(created_at=timezone.make_aware(datetime.combine(day, clock)))
        return ticket

    def day(self, days_ago):
        return (self.today - timedelta(days=days_ago)).isoformat()

    def found(self, **asked):
        response = self.client.get(LIST, asked)
        return sorted(ticket.title for ticket in response.context["incidents"]), response

    def titles(self, *days_ago):
        return sorted(f"Filed {number} days ago" for number in days_ago)

    def test_with_no_days_the_auditor_sees_every_ticket(self):
        titles, response = self.found()
        self.assertEqual(titles, self.titles(0, 1, 2, 3, 4))
        self.assertNotContains(response, "date-search-count")

    def test_both_days_are_included(self):
        titles, response = self.found(**{"from": self.day(3), "to": self.day(1)})
        self.assertEqual(titles, self.titles(1, 2, 3))
        self.assertContains(response, "3 tickets filed from ")

    def test_only_a_first_day_means_from_that_day_on(self):
        titles, response = self.found(**{"from": self.day(1)})
        self.assertEqual(titles, self.titles(0, 1))
        self.assertContains(response, " on</p>")

    def test_only_a_last_day_means_up_to_that_day(self):
        titles, response = self.found(to=self.day(3))
        self.assertEqual(titles, self.titles(3, 4))
        self.assertContains(response, "2 tickets filed up to ")

    def test_one_day_alone_finds_that_days_tickets(self):
        titles, response = self.found(**{"from": self.day(2), "to": self.day(2)})
        self.assertEqual(titles, self.titles(2))
        self.assertContains(response, "1 ticket filed from ")

    def test_a_day_runs_from_midnight_to_midnight_on_the_sites_own_clock(self):
        yesterday = self.today - timedelta(days=1)
        self.ticket_at("First minute", yesterday, time(0, 1))
        self.ticket_at("Last minute", yesterday, time(23, 59))
        self.ticket_at("Just after", self.today, time(0, 1))
        titles, _ = self.found(**{"from": self.day(1), "to": self.day(1)})
        self.assertEqual(titles, ["Filed 1 days ago", "First minute", "Last minute"])

    def test_days_with_no_ticket_find_nothing_and_say_so(self):
        titles, response = self.found(**{"from": self.day(30), "to": self.day(20)})
        self.assertEqual(titles, [])
        self.assertContains(response, "0 tickets filed from ")

    def test_a_first_day_after_the_last_day_is_refused_and_nothing_is_narrowed(self):
        titles, response = self.found(**{"from": self.day(1), "to": self.day(3)})
        self.assertEqual(titles, self.titles(0, 1, 2, 3, 4))
        self.assertContains(response, "The first day cannot be after the last day")

    def test_something_that_is_not_a_day_is_refused_and_nothing_is_narrowed(self):
        for typed in ("yesterday", "2026-13-45", "12/01/2026", "' OR 1=1 --"):
            titles, response = self.found(**{"from": typed})
            self.assertEqual(titles, self.titles(0, 1, 2, 3, 4), typed)
            self.assertContains(response, "Pick each day from the calendar", msg_prefix=typed)

    def test_the_days_stay_in_the_boxes_and_clear_shows_only_after_a_search(self):
        _, response = self.found(**{"from": self.day(3), "to": self.day(1)})
        self.assertContains(response, f'name="from" class="form-input" value="{self.day(3)}"')
        self.assertContains(response, f'name="to" class="form-input" value="{self.day(1)}"')
        self.assertContains(response, ">Clear</a>")
        self.assertNotContains(self.client.get(LIST), ">Clear</a>")

    def test_a_removed_ticket_is_not_found(self):
        Incident.objects.filter(pk=self.filed[1].pk).update(is_deleted=True)
        titles, _ = self.found(**{"from": self.day(2), "to": self.day(0)})
        self.assertEqual(titles, self.titles(0, 2))

    def test_the_search_is_for_the_auditor_only(self):
        self.client.force_login(self.ann)
        response = self.client.get(LIST, {"from": self.day(1), "to": self.day(1)})
        self.assertNotContains(response, "Filed from")
        self.assertEqual(len(response.context["incidents"]), 5)
        self.assertIsNone(response.context["date_search"])

    def test_the_auditor_sees_the_two_boxes(self):
        response = self.client.get(LIST)
        self.assertContains(response, "Filed from")
        self.assertContains(response, "Filed to")
        self.assertContains(response, 'type="date"', count=2)
