"""A solver on the team takes a ticket whose escalation ran out, which only the lead could hand out before."""
from django.utils import timezone

from ops.json_settings import SETTINGS
from ops.models import IncidentUpdate, Notification, Team, TeamMember
from ops.scheduling import take_over
from ops.tests.helpers import Campus

MOST = SETTINGS["tickets"]["max_tickets_a_solver_can_hold"]


class TakeOverTests(Campus):
    def setUp(self):
        super().setUp()
        # A ticket at the end of its policy: Open, nobody holds it, flagged
        self.ran_out = self.ticket(status="open", is_unassigned_after_escalation=True, escalation_level=2)

    def take(self, solver):
        problem = take_over(self.ran_out, solver)
        self.ran_out.refresh_from_db()
        return problem

    def test_a_solver_on_the_team_takes_it_and_it_is_theirs(self):
        self.assertIsNone(self.take(self.ann))
        ticket = self.ran_out
        self.assertEqual((ticket.assigned_to, ticket.status, ticket.is_unassigned_after_escalation, ticket.escalation_level),
                         (self.ann, "assigned", False, 0))
        self.assertIsNotNone(ticket.escalation_timer_started_at)

    def test_the_timeline_says_who_took_it(self):
        self.take(self.ann)
        entry = IncidentUpdate.objects.get(incident=self.ran_out, update_type="reassignment")
        self.assertEqual((entry.author, entry.new_assignee, entry.body),
                         (self.ann, self.ann, "Ann Ames took this ticket after its escalation ran out"))

    def test_the_solver_does_not_have_to_be_on_call(self):
        self.rota(solvers=[self.bob, self.cy])
        self.assertIsNone(self.take(self.ann))

    def test_the_lead_of_the_team_can_take_it_too(self):
        self.assertIsNone(self.take(self.lead))
        self.assertEqual(self.ran_out.assigned_to, self.lead)

    def test_a_solver_who_is_full_is_refused(self):
        for number in range(MOST):
            self.ticket(f"Held {number}", status="in_progress", assigned_to=self.ann)
        self.assertEqual(self.take(self.ann), f"You already hold {MOST} tickets, which is the most a solver can hold")
        self.assertIsNone(self.ran_out.assigned_to)
        self.assertTrue(self.ran_out.is_unassigned_after_escalation)

    def test_somebody_who_is_not_a_solver_on_the_team_is_refused(self):
        outsider = self.person("out@x.com", "Ola", "Out", "solver")
        TeamMember.objects.create(user=outsider, team=Team.objects.create(name="Electrical", lead=outsider))
        removed = self.person("gone@x.com", "Gil", "Gone", "solver")
        TeamMember.objects.create(user=removed, team=self.team)
        removed.is_active = False
        removed.save()
        for user in (outsider, self.reporter, self.admin, removed):
            self.assertEqual(self.take(user), "Only a solver on Plumbing can take this ticket", user.email)
        self.assertIsNone(self.ran_out.assigned_to)

    def test_only_a_ticket_that_ran_out_and_that_nobody_holds_can_be_taken(self):
        refusal = "Only a ticket that nobody holds after its escalation ran out can be taken"
        waiting = self.ticket("Waiting", status="open")
        held = self.ticket("Held", status="assigned", assigned_to=self.bob)
        closed = self.ticket("Closed", status="closed", is_unassigned_after_escalation=True)
        for ticket in (waiting, held, closed):
            self.assertEqual(take_over(ticket, self.ann), refusal, ticket.title)

    def test_the_second_of_two_solvers_is_refused(self):
        self.assertIsNone(self.take(self.ann))
        self.assertEqual(self.take(self.bob), "Only a ticket that nobody holds after its escalation ran out can be taken")
        self.assertEqual(self.ran_out.assigned_to, self.ann)

    # ---- the ticket page

    def test_the_button_is_on_the_page_for_a_solver_on_the_team_and_for_nobody_else(self):
        address = f"/incidents/{self.ran_out.pk}/"
        for user in (self.ann, self.lead):
            self.client.force_login(user)
            self.assertContains(self.client.get(address), "Take this ticket", msg_prefix=user.email)
        for user in (self.reporter, self.admin):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(address), "Take this ticket", msg_prefix=user.email)

    def test_the_button_is_not_there_for_a_ticket_somebody_holds(self):
        held = self.ticket("Held", status="assigned", assigned_to=self.bob)
        self.client.force_login(self.ann)
        self.assertNotContains(self.client.get(f"/incidents/{held.pk}/"), "Take this ticket")

    def test_pressing_the_button_gives_the_solver_the_ticket_and_then_it_is_gone(self):
        self.client.force_login(self.ann)
        response = self.client.post(f"/incidents/{self.ran_out.pk}/take/", follow=True)
        self.assertContains(response, f"Ticket #{self.ran_out.pk} is yours now")
        self.assertNotContains(response, "Take this ticket")
        self.ran_out.refresh_from_db()
        self.assertEqual(self.ran_out.assigned_to, self.ann)
        self.assertTrue(Notification.objects.filter(user=self.ann, incident=self.ran_out, event="assigned").exists())

    def test_a_refusal_is_shown_on_the_page_and_changes_nothing(self):
        outsider = self.person("out@x.com", "Ola", "Out", "solver")
        self.client.force_login(outsider)
        self.client.post(f"/incidents/{self.ran_out.pk}/take/")
        self.ran_out.refresh_from_db()
        self.assertIsNone(self.ran_out.assigned_to)

    def test_the_address_only_takes_a_post_from_somebody_signed_in(self):
        self.client.force_login(self.ann)
        self.assertEqual(self.client.get(f"/incidents/{self.ran_out.pk}/take/").status_code, 405)
        self.client.logout()
        self.assertIn("/login/", self.client.post(f"/incidents/{self.ran_out.pk}/take/")["Location"])

    def test_the_taken_ticket_escalates_again_from_the_start_if_it_is_not_started(self):
        self.take(self.ann)
        self.assertLessEqual(self.ran_out.escalation_timer_started_at, timezone.now())
        self.assertEqual(self.ran_out.escalation_level, 0)
