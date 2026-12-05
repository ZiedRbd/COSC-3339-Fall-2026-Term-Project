"""An administrator edits the on-call schedule and the escalation policy of any team."""
from datetime import timedelta

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone

from ops.access import can_edit_schedule_and_policy
from ops.models import EscalationTier, Shift, Team
from ops.tests.helpers import Campus
from ops.tests.test_schedule_page import parts

SCHEDULE_REFUSAL = "Only the lead of Plumbing or an administrator can edit its schedule"
POLICY_REFUSAL = "Only the lead of Plumbing or an administrator can edit its escalation policy"


class AdministratorEditsScheduleAndPolicyTests(Campus):
    def setUp(self):
        super().setUp()
        # One shift running right now, on the hour, so the schedule starts covered
        self.this_hour = timezone.localtime(timezone.now()).replace(minute=0, second=0, microsecond=0)
        self.running = Shift.objects.create(team=self.team, solver=self.ann, created_by=self.lead,
                                            starts_at=self.this_hour - timedelta(hours=1),
                                            ends_at=self.this_hour + timedelta(hours=7))
        self.schedule = f"/schedule/{self.team.pk}/"
        self.policy = f"/policy/{self.team.pk}/"
        self.client.force_login(self.admin)

    def shift_fields(self, solver, start_in_hours, end_in_hours):
        return {"solver": solver.pk, **parts("starts_at", self.this_hour + timedelta(hours=start_in_hours)),
                **parts("ends_at", self.this_hour + timedelta(hours=end_in_hours))}

    def add_shift(self, solver, start_in_hours, end_in_hours):
        return self.client.post(self.schedule, self.shift_fields(solver, start_in_hours, end_in_hours), follow=True)

    def tiers(self):
        return [(tier.tier_number, tier.escalate_to, tier.escalate_to_user, tier.wait_minutes)
                for tier in self.team.escalation_tiers.all()]

    # ---- who may edit

    def test_an_administrator_and_the_teams_own_lead_may_edit_and_nobody_else(self):
        other_lead = self.person("other@x.com", "Olga", "Other", "solver")
        Team.objects.create(name="Electrical", lead=other_lead)
        auditor = self.person("aud@x.com", "Audie", "Tor", "auditor")
        for user in (self.admin, self.lead):
            self.assertTrue(can_edit_schedule_and_policy(user, self.team), user.email)
        for user in (self.ann, self.reporter, auditor, other_lead, AnonymousUser(), None):
            self.assertFalse(can_edit_schedule_and_policy(user, self.team), getattr(user, "email", user))

    def test_a_removed_administrator_and_a_removed_lead_may_not_edit(self):
        for user in (self.admin, self.lead):
            user.is_active = False
            user.save()
            self.assertFalse(can_edit_schedule_and_policy(user, self.team), user.email)

    # ---- the schedule

    def test_the_administrator_opens_a_schedule_from_the_console_and_goes_back_to_it(self):
        html = self.client.get(self.schedule).content.decode()
        self.assertIn("Plumbing: on-call schedule", html)
        self.assertIn("Ann Ames", html)
        self.assertIn('<a href="/console/?tab=teams" class="back-link">Back to the console</a>', html)
        self.assertNotIn("Back to the calendar", html)
        # The administrator is not a solver, so the console is the page they are on in the navigation
        self.assertIn('title="Console" aria-current="page"', html)

    def test_the_administrator_adds_a_shift_and_is_recorded_as_who_scheduled_it(self):
        response = self.add_shift(self.bob, 7, 15)
        self.assertContains(response, "Shift added")
        added = Shift.objects.get(solver=self.bob)
        self.assertEqual((added.team, added.created_by, added.on_call_role), (self.team, self.admin, "primary"))

    def test_the_administrator_is_held_to_the_same_schedule_rules_as_a_lead(self):
        self.assertIn("missing coverage", self.add_shift(self.bob, 9, 17).content.decode().lower())
        self.assertIn("double booked", self.add_shift(self.bob, 5, 13).content.decode().lower())
        # Ann has the shift that is running, so the next one cannot be hers too
        self.add_shift(self.ann, 7, 15)
        self.assertEqual(list(Shift.objects.all()), [self.running])

    def test_the_administrator_edits_a_shift(self):
        self.add_shift(self.bob, 7, 15)
        second = Shift.objects.get(solver=self.bob)
        response = self.client.post(f"{self.schedule}{second.pk}/edit/", self.shift_fields(self.cy, 7, 13), follow=True)
        self.assertContains(response, "Shift updated")
        second.refresh_from_db()
        self.assertEqual((second.solver, second.ends_at), (self.cy, self.this_hour + timedelta(hours=13)))

    def test_the_administrator_deletes_a_shift_but_not_one_that_would_leave_a_hole(self):
        self.add_shift(self.bob, 7, 15)
        second = Shift.objects.get(solver=self.bob)
        self.client.post(f"{self.schedule}{self.running.pk}/delete/")
        self.assertEqual(Shift.objects.count(), 2)
        self.assertContains(self.client.post(f"{self.schedule}{second.pk}/delete/", follow=True), "Shift removed")
        self.assertEqual(list(Shift.objects.all()), [self.running])

    def test_a_waiting_ticket_is_handed_out_when_the_administrator_adds_cover(self):
        self.running.delete()
        waiting = self.ticket(status="open")
        response = self.client.post(self.schedule, {
            "solver": self.bob.pk, **parts("starts_at", self.this_hour), **parts("ends_at", self.this_hour + timedelta(hours=8)),
        }, follow=True)
        self.assertContains(response, "1 waiting ticket assigned to the solver on call")
        waiting.refresh_from_db()
        self.assertEqual((waiting.assigned_to, waiting.status), (self.bob, "assigned"))

    # ---- the escalation policy

    def test_the_administrator_opens_a_policy_and_the_page_names_the_lead_and_not_you(self):
        html = self.client.get(self.policy).content.decode()
        self.assertIn("Plumbing: escalation policy", html)
        self.assertIn("The ticket turns red and unassigned, and the team lead is notified to reassign it.", html)
        self.assertIn("for the team lead to reassign", html)
        self.assertNotIn("you are notified", html)
        self.assertNotIn("for you to reassign", html)
        self.assertIn('title="Console" aria-current="page"', html)

    def test_the_administrator_adds_changes_and_removes_tiers(self):
        self.assertContains(self.client.post(self.policy, {"action": "add", "target": f"user:{self.ann.pk}",
                                                           "wait_minutes": 7}, follow=True), "Tier 3 added")
        first = self.team.escalation_tiers.get(tier_number=1)
        self.assertContains(self.client.post(self.policy, {"action": "save", "tier": first.pk,
                                                           f"t{first.pk}-wait_minutes": 9}, follow=True), "Tier 1 saved")
        self.assertEqual(self.tiers(), [(1, "on_call", None, 9), (2, "lead", None, 10), (3, "user", self.ann, 7)])
        second = self.team.escalation_tiers.get(tier_number=2)
        self.assertContains(self.client.post(self.policy, {"action": "remove", "tier": second.pk}, follow=True),
                            "Tier removed")
        self.assertEqual(self.tiers(), [(1, "on_call", None, 9), (2, "user", self.ann, 7)])

    def test_the_administrator_is_held_to_the_same_policy_rules_as_a_lead(self):
        first = self.team.escalation_tiers.get(tier_number=1)
        self.assertContains(self.client.post(self.policy, {"action": "remove", "tier": first.pk}, follow=True),
                            "Tier 1 is the on-call solver and cannot be removed")
        self.client.post(self.policy, {"action": "add", "target": "lead", "wait_minutes": 0})
        self.assertEqual(self.tiers(), [(1, "on_call", None, 5), (2, "lead", None, 10)])

    def test_the_administrator_turns_the_administration_tier_on_and_off(self):
        self.client.post(self.policy, {"action": "administration", "administration": "on"})
        self.assertEqual(self.team.escalation_tiers.get(tier_number=3).escalate_to, "administration")
        self.client.post(self.policy, {"action": "administration"})
        self.assertFalse(self.team.escalation_tiers.filter(escalate_to="administration").exists())

    def test_a_tier_of_another_team_cannot_be_reached_through_this_teams_page(self):
        other = Team.objects.create(name="Electrical", lead=self.lead)
        foreign = EscalationTier.objects.create(team=other, tier_number=1, escalate_to="on_call", wait_minutes=5)
        self.assertEqual(self.client.post(self.policy, {"action": "save", "tier": foreign.pk,
                                                        f"t{foreign.pk}-wait_minutes": 99}).status_code, 404)
        foreign.refresh_from_db()
        self.assertEqual(foreign.wait_minutes, 5)

    # ---- everybody else, and the edges

    def test_everybody_else_is_still_sent_away_and_nothing_changes(self):
        other_lead = self.person("other@x.com", "Olga", "Other", "solver")
        Team.objects.create(name="Electrical", lead=other_lead)
        auditor = self.person("aud@x.com", "Audie", "Tor", "auditor")
        tiers_before = self.tiers()
        for user in (self.ann, self.reporter, auditor, other_lead):
            self.client.force_login(user)
            self.assertContains(self.client.get(self.schedule, follow=True), SCHEDULE_REFUSAL, msg_prefix=user.email)
            self.assertContains(self.client.get(self.policy, follow=True), POLICY_REFUSAL, msg_prefix=user.email)
            self.add_shift(self.bob, 7, 15)
            self.client.post(f"{self.schedule}{self.running.pk}/edit/", self.shift_fields(self.cy, -1, 7))
            self.client.post(f"{self.schedule}{self.running.pk}/delete/")
            self.client.post(self.policy, {"action": "add", "target": "lead", "wait_minutes": 3})
            self.client.post(self.policy, {"action": "administration", "administration": "on"})
            self.assertEqual(list(Shift.objects.all()), [self.running], user.email)
            self.running.refresh_from_db()
            self.assertEqual(self.running.solver, self.ann, user.email)
            self.assertEqual(self.tiers(), tiers_before, user.email)

    def test_somebody_signed_out_is_sent_to_the_login_page(self):
        self.client.logout()
        for address in (self.schedule, self.policy, f"{self.schedule}{self.running.pk}/edit/"):
            response = self.client.get(address)
            self.assertEqual(response.status_code, 302)
            self.assertIn("/login/", response["Location"])

    def test_a_removed_team_is_not_found_for_an_administrator_either(self):
        self.team.is_active = False
        self.team.save()
        for address in (self.schedule, self.policy, f"{self.schedule}{self.running.pk}/edit/",
                        f"{self.schedule}{self.running.pk}/delete/"):
            self.assertEqual(self.client.get(address).status_code, 404, address)

    def test_the_lead_still_sees_their_own_pages_as_before(self):
        self.client.force_login(self.lead)
        schedule = self.client.get(self.schedule).content.decode()
        self.assertIn("Back to the calendar", schedule)
        self.assertNotIn("Back to the console", schedule)
        self.assertIn('title="Calendar" aria-current="page"', schedule)
        policy = self.client.get(self.policy).content.decode()
        self.assertIn("The ticket turns red and unassigned, and you are notified to reassign it.", policy)
        self.assertIn("for you to reassign", policy)

    def test_an_administrator_who_leads_the_team_is_treated_as_its_lead(self):
        self.lead.is_superuser = True
        self.lead.save()
        self.client.force_login(self.lead)
        self.assertContains(self.client.get(self.schedule), "Back to the calendar")
        self.assertContains(self.client.get(self.policy), "you are notified to reassign it")

    # ---- the ways in

    def test_the_teams_tab_of_the_console_links_to_each_teams_schedule_and_policy(self):
        other = Team.objects.create(name="Electrical", lead=self.lead)
        html = self.client.get("/console/?tab=teams").content.decode()
        for team in (self.team, other):
            self.assertIn(f'<a href="?tab=schedules&amp;team={team.pk}" class="btn-small">Schedule</a>', html)
            self.assertIn(f'<a href="?tab=policies&amp;team={team.pk}" class="btn-small">Escalation policy</a>', html)

    def test_the_calendar_gives_an_administrator_who_is_a_solver_the_edit_links(self):
        self.ann.is_superuser = True
        self.ann.save()
        self.client.force_login(self.ann)
        calendar = self.client.get("/calendar/").content.decode()
        self.assertIn(f'href="/schedule/{self.team.pk}/"', calendar)
        self.assertIn(f'href="/policy/{self.team.pk}/"', calendar)
        # She is not the lead, so the schedule sends her back to the console
        self.assertContains(self.client.get(self.schedule), "Back to the console")

    def test_a_plain_solver_gets_no_edit_links_on_the_calendar(self):
        self.client.force_login(self.bob)
        calendar = self.client.get("/calendar/").content.decode()
        self.assertIn("Plumbing", calendar)
        self.assertNotIn("Edit schedule", calendar)
        self.assertNotIn(f"/schedule/{self.team.pk}/", calendar)


class SchedulesAndPoliciesInTheConsoleTests(Campus):
    """The two editors are tabs of the console: the team's own page, shown inside the console page."""

    def setUp(self):
        super().setUp()
        self.other = Team.objects.create(name="Electrical", lead=self.lead)
        self.client.force_login(self.admin)

    def console(self, address="/console/"):
        return " ".join(self.client.get(address).content.decode().split())

    def test_the_console_has_a_schedules_tab_and_a_policies_tab(self):
        html = self.console()
        for tab in ("schedules", "policies"):
            self.assertIn(f'id="tab-{tab}"', html)
            self.assertIn(f'id="panel-{tab}"', html)

    def test_each_tab_shows_the_first_team_until_another_is_picked(self):
        html = self.console("/console/?tab=schedules")
        first = Team.objects.filter(is_active=True).order_by("name").first()
        self.assertIn(f'title="On-call schedule of {first.name}" src="/schedule/{first.pk}/"', html)
        self.assertIn(f'title="Escalation policy of {first.name}" src="/policy/{first.pk}/"', html)

    def test_the_address_picks_the_team_and_marks_it(self):
        html = self.console(f"/console/?tab=policies&team={self.team.pk}")
        self.assertIn(f'src="/policy/{self.team.pk}/"', html)
        self.assertIn(f'<a href="?tab=policies&amp;team={self.team.pk}" class="console-team is-on" aria-current="true">Plumbing</a>', html)
        self.assertIn(f'<a href="?tab=policies&amp;team={self.other.pk}" class="console-team">Electrical</a>', html)

    def test_a_team_that_does_not_exist_or_was_removed_falls_back_to_the_first(self):
        self.other.is_active = False
        self.other.save()
        for wanted in ("999999", "abc", str(self.other.pk), ""):
            self.assertIn(f'src="/schedule/{self.team.pk}/"', self.console(f"/console/?tab=schedules&team={wanted}"), wanted)

    def test_with_no_team_the_tabs_say_so(self):
        Team.objects.update(is_active=False)
        html = self.console("/console/?tab=schedules")
        self.assertIn("No teams yet. Add one on the Teams tab.", html)
        self.assertNotIn("<iframe", html)

    def test_the_two_editors_may_be_shown_in_a_frame_of_this_site_and_other_pages_may_not(self):
        for address in (f"/schedule/{self.team.pk}/", f"/policy/{self.team.pk}/"):
            self.assertEqual(self.client.get(address)["X-Frame-Options"], "SAMEORIGIN", address)
        self.assertEqual(self.client.get("/console/")["X-Frame-Options"], "DENY")

    def test_inside_the_frame_the_page_leaves_out_the_navigation(self):
        address = f"/schedule/{self.team.pk}/"
        self.assertContains(self.client.get(address, headers={"Sec-Fetch-Dest": "iframe"}), 'class="base-body is-embedded"')
        self.assertContains(self.client.get(address), 'class="base-body"')
        self.assertContains(self.client.get(address, headers={"Sec-Fetch-Dest": "document"}), 'class="base-body"')

    def test_the_administrator_saves_a_shift_from_inside_the_frame(self):
        this_hour = timezone.localtime(timezone.now()).replace(minute=0, second=0, microsecond=0)
        response = self.client.post(f"/schedule/{self.team.pk}/", {
            "solver": self.ann.pk, **parts("starts_at", this_hour), **parts("ends_at", this_hour + timedelta(hours=8)),
        }, headers={"Sec-Fetch-Dest": "iframe"}, follow=True)
        self.assertContains(response, "Shift added")
        self.assertContains(response, "is-embedded")
        self.assertEqual(Shift.objects.get().created_by, self.admin)
