"""What an audit of the system found and what was fixed: the auditor's view, and the Tickets tab of the console."""
from ops.json_settings import SETTINGS
from ops.models import Incident, IncidentUpdate
from ops.tests.helpers import Campus


class TheAuditorOnlyReadsTests(Campus):
    def setUp(self):
        super().setUp()
        self.auditor = self.person("aud@x.com", "Audie", "Tor", "auditor")

    def test_an_auditor_reads_the_whole_timeline_with_the_reason_of_an_override(self):
        ticket = self.ticket(status="assigned", assigned_to=self.ann)
        IncidentUpdate.objects.create(incident=ticket, author=self.admin, update_type="override",
                                      body="Solver changed from Ann Ames to Bob Bell. Reason: Ann is off sick",
                                      old_assignee=self.ann, new_assignee=self.bob)
        self.client.force_login(self.auditor)
        self.assertContains(self.client.get(f"/incidents/{ticket.pk}/"), "Reason: Ann is off sick")
        self.client.force_login(self.reporter)
        self.assertNotContains(self.client.get(f"/incidents/{ticket.pk}/"), "Reason: Ann is off sick")

    def test_an_auditor_sees_that_an_escalation_ran_out(self):
        ticket = self.ticket(status="open", is_unassigned_after_escalation=True)
        self.client.force_login(self.auditor)
        self.assertContains(self.client.get(f"/incidents/{ticket.pk}/"), "It is unassigned and needs attention.")

    def test_a_reporter_who_became_an_auditor_cannot_edit_the_ticket_they_filed(self):
        ticket = self.ticket("My own ticket", status="open")
        self.reporter.role = "auditor"
        self.reporter.save()
        self.client.force_login(self.reporter)
        self.client.post(f"/incidents/{ticket.pk}/edit/", {"title": "Changed by an auditor", "description": "x",
                                                            "service": self.service.pk, "priority": "low"})
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, "My own ticket")
        self.assertNotContains(self.client.get(f"/incidents/{ticket.pk}/"), "Edit details")

    def test_a_solver_who_became_an_auditor_cannot_edit_a_ticket_they_once_held(self):
        ticket = self.ticket("Held by Ann", status="resolved", assigned_to=self.ann)
        self.ann.teammember_set.all().delete()
        self.ann.role = "auditor"
        self.ann.save()
        self.client.force_login(self.ann)
        self.client.post(f"/incidents/{ticket.pk}/edit/", {"title": "Changed by an auditor", "description": "x",
                                                            "service": self.service.pk, "priority": "low"})
        ticket.refresh_from_db()
        self.assertEqual(ticket.title, "Held by Ann")

    def test_an_auditor_opening_the_list_or_a_ticket_hands_nothing_out(self):
        self.rota()
        waiting = self.ticket("Waiting", status="open")
        self.client.force_login(self.auditor)
        self.client.get("/incidents/list")
        self.client.get(f"/incidents/{waiting.pk}/")
        waiting.refresh_from_db()
        self.assertEqual((waiting.status, waiting.assigned_to), ("open", None))

    def test_a_solver_opening_the_same_ticket_still_gets_it_handed_out(self):
        self.rota()
        waiting = self.ticket("Waiting", status="open")
        self.client.force_login(self.bob)
        self.client.get(f"/incidents/{waiting.pk}/")
        waiting.refresh_from_db()
        self.assertEqual((waiting.status, waiting.assigned_to), ("assigned", self.ann))


class TheTicketsTabTests(Campus):
    def setUp(self):
        super().setUp()
        self.leak = self.ticket("Leak under the sink in room 204")
        self.light = self.ticket("Hallway light keeps flickering")
        self.client.force_login(self.admin)

    def console(self, **asked):
        return " ".join(self.client.get("/console/", {"tab": "tickets", **asked}).content.decode().split())

    def test_a_ticket_is_found_by_its_number_with_or_without_the_sign(self):
        for typed in (str(self.leak.pk), f"#{self.leak.pk}"):
            html = self.console(find=typed)
            self.assertIn("Leak under the sink", html, typed)
            self.assertNotIn("Hallway light", html, typed)
            self.assertIn("1 ticket found among all 2", html, typed)

    def test_a_ticket_is_found_by_words_of_its_title_in_any_order_and_case(self):
        html = self.console(find="SINK leak")
        self.assertIn("Leak under the sink", html)
        self.assertNotIn("Hallway light", html)

    def test_a_search_reaches_a_ticket_older_than_the_newest_ones_listed(self):
        shown = SETTINGS["administrator_console"]["newest_tickets_shown"]
        Incident.objects.bulk_create([
            Incident(title=f"Filler {number}", description="d", service=self.service, reported_by=self.reporter)
            for number in range(shown + 5)])
        self.assertNotIn("Leak under the sink", self.console())
        self.assertIn("Search to reach an older one.", self.console())
        self.assertIn("Leak under the sink", self.console(find="sink"))

    def test_a_search_that_finds_nothing_says_so_and_a_removed_ticket_is_not_found(self):
        Incident.objects.filter(pk=self.light.pk).update(is_deleted=True)
        self.assertIn("No ticket matches that search.", self.console(find="flickering"))
        self.assertIn("0 tickets found among all 1", self.console(find="no such thing"))

    def test_a_ticket_opens_on_the_console_page_and_not_in_another_browser_tab(self):
        html = self.console()
        self.assertIn(f'href="?tab=tickets&amp;open={self.leak.pk}"', html)
        self.assertNotIn('target="_blank"', html)
        opened = self.console(open=str(self.leak.pk))
        self.assertIn(f'<iframe class="console-frame" title="Ticket {self.leak.pk}" src="/incidents/{self.leak.pk}/"></iframe>', opened)
        self.assertIn("Back to the list", opened)

    def test_going_back_keeps_the_search(self):
        opened = self.console(open=str(self.leak.pk), find="sink")
        self.assertIn('<a href="?tab=tickets&amp;find=sink" class="btn-small">Back to the list</a>', opened)

    def test_a_ticket_that_does_not_exist_or_was_removed_shows_the_list(self):
        Incident.objects.filter(pk=self.light.pk).update(is_deleted=True)
        for wanted in ("999999", "abc", str(self.light.pk)):
            html = self.console(open=wanted)
            # The Schedules and Policies tabs have frames of their own, so look for the ticket's
            self.assertFalse('title="Ticket ' in html, wanted)
            self.assertIn("Leak under the sink", html, wanted)

    def test_the_ticket_page_may_be_shown_in_a_frame_of_this_site_and_leaves_out_the_navigation_there(self):
        response = self.client.get(f"/incidents/{self.leak.pk}/", headers={"Sec-Fetch-Dest": "iframe"})
        self.assertEqual(response["X-Frame-Options"], "SAMEORIGIN")
        self.assertContains(response, 'class="base-body is-embedded"')


class ThePhotoLimitTests(Campus):
    def test_a_reporter_can_send_fifteen_photos_in_an_hour(self):
        self.assertEqual(SETTINGS["snap_and_report"]["photos_a_reporter_can_send_in_an_hour"], 15)
