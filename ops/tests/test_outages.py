"""Outage banners: when one goes up by itself, when it comes down, what an administrator does, and what the pages show."""
import copy
import io
from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from ops import outages
from ops.json_settings import SETTINGS, problems_in
from ops.models import Incident, Notification, Outage, Service, User
from ops.outages import (announce_outage, change_outage_message, check_for_outage, check_for_outages, end_finished_outages,
                         end_outage, open_outages)
from ops.removal import remove_service
from ops.tests.helpers import GOOD_PASSWORD, Campus

BANNER = SETTINGS["outage_banner"]
NEEDED = BANNER["tickets_on_one_service_that_open_an_outage"]
MINUTES = BANNER["minutes_those_tickets_are_filed_within"]
WRITTEN_BY_THE_SYSTEM = ("Several people have reported a problem with Pipes. The team knows about it, "
                         "so there is no need to report it again.")


class OutageCase(Campus):
    def reports(self, how_many, minutes_ago=1, service=None, **fields):
        """Tickets against a service, filed this many minutes ago."""
        filed_at = timezone.now() - timedelta(minutes=minutes_ago)
        tickets = []
        for number in range(how_many):
            ticket = Incident.objects.create(title=f"No water {number}", description="d", service=service or self.service,
                                             reported_by=self.reporter, assigned_team=self.team, **fields)
            Incident.objects.filter(pk=ticket.pk).update(created_at=filed_at)
            tickets.append(ticket)
        return tickets

    def told(self, user):
        return list(Notification.objects.filter(user=user, event="outage").values_list("message", flat=True))


class GoingUpByItselfTests(OutageCase):
    def test_the_ticket_that_reaches_the_number_opens_one_outage(self):
        self.reports(NEEDED - 1)
        self.assertIsNone(check_for_outage(self.service))
        self.assertEqual(Outage.objects.count(), 0)
        self.reports(1)
        outage = check_for_outage(self.service)
        self.assertEqual((outage.service, outage.message, outage.created_by, outage.ended_at),
                         (self.service, WRITTEN_BY_THE_SYSTEM, None, None))
        self.assertTrue(outage.is_automatic)
        self.assertEqual(list(open_outages()), [outage])
        # More tickets do not open a second banner for the same service
        self.reports(NEEDED)
        self.assertIsNone(check_for_outage(self.service))
        self.assertEqual(Outage.objects.count(), 1)

    def test_tickets_filed_before_the_last_few_minutes_do_not_count(self):
        self.reports(NEEDED - 1, minutes_ago=MINUTES + 1)
        self.reports(1)
        self.assertIsNone(check_for_outage(self.service))
        self.reports(NEEDED - 1, minutes_ago=MINUTES - 1)
        self.assertIsNotNone(check_for_outage(self.service))

    def test_each_service_is_counted_on_its_own(self):
        taps = Service.objects.create(name="Taps", owning_team=self.team)
        self.reports(NEEDED - 1)
        self.reports(NEEDED - 1, service=taps)
        self.assertIsNone(check_for_outage(self.service))
        self.assertIsNone(check_for_outage(taps))
        self.reports(1, service=taps)
        self.assertEqual(check_for_outage(taps).service, taps)
        self.assertIsNone(check_for_outage(self.service))

    def test_finished_and_deleted_tickets_do_not_count(self):
        self.reports(NEEDED - 1)
        self.reports(1, status="resolved")
        self.reports(1, status="closed")
        self.reports(1, is_deleted=True)
        self.assertIsNone(check_for_outage(self.service))
        self.reports(1, status="in_progress")
        self.assertIsNotNone(check_for_outage(self.service))

    def test_a_removed_service_and_no_service_open_nothing(self):
        self.reports(NEEDED)
        self.service.is_active = False
        self.service.save()
        self.assertIsNone(check_for_outage(self.service))
        self.assertIsNone(check_for_outage(None))
        self.assertEqual(Outage.objects.count(), 0)

    def test_the_administrators_and_the_lead_are_told_once_each(self):
        second_administrator = User.objects.create_superuser(
            username="second@x.com", email="second@x.com", password=GOOD_PASSWORD, first_name="Sam", last_name="Second")
        self.reports(NEEDED)
        check_for_outage(self.service)
        sentence = (f"An outage banner is now showing for Pipes: {NEEDED} tickets were filed in {MINUTES} minutes. "
                    f"It comes down when those tickets are finished, or when an administrator ends it.")
        for person in (self.admin, second_administrator, self.lead):
            self.assertEqual(self.told(person), [sentence])
        for person in (self.reporter, self.ann):
            self.assertEqual(self.told(person), [])

    def test_a_lead_who_is_also_an_administrator_is_told_once(self):
        self.lead.is_superuser = True
        self.lead.save()
        self.reports(NEEDED)
        check_for_outage(self.service)
        self.assertEqual(len(self.told(self.lead)), 1)

    def test_a_service_with_no_team_still_gets_its_banner(self):
        lost = Service.objects.create(name="Lost and Found", owning_team=None)
        for number in range(NEEDED):
            Incident.objects.create(title=f"Lost {number}", description="d", service=lost, reported_by=self.reporter)
        self.assertEqual(check_for_outage(lost).service, lost)
        self.assertEqual(len(self.told(self.admin)), 1)

    def test_the_numbers_come_from_the_settings(self):
        self.reports(2, minutes_ago=3)
        self.assertIsNone(check_for_outage(self.service))
        with mock.patch.object(outages, "TICKETS_THAT_OPEN_AN_OUTAGE", 2):
            with mock.patch.object(outages, "FILED_WITHIN", timedelta(minutes=2)):
                self.assertIsNone(check_for_outage(self.service))
            self.assertIsNotNone(check_for_outage(self.service))

    def test_the_message_the_system_writes_comes_from_the_settings(self):
        self.reports(NEEDED)
        with mock.patch.dict(outages.BANNER, {"message_the_system_writes": "{service} is down."}):
            self.assertEqual(check_for_outage(self.service).message, "Pipes is down.")

    def test_filing_the_ticket_that_reaches_the_number_puts_the_banner_up(self):
        self.reports(NEEDED - 1)
        self.client.force_login(self.reporter)
        self.assertNotContains(self.client.get("/"), "outage-banner")
        self.client.post("/incidents/form", {"title": "No water at all", "description": "d", "priority": "medium",
                                             "service": self.service.pk, "building": "", "room": ""})
        self.assertEqual(Incident.objects.filter(title="No water at all").count(), 1)
        self.assertEqual(open_outages().count(), 1)
        self.assertContains(self.client.get("/"), WRITTEN_BY_THE_SYSTEM)


class ComingDownTests(OutageCase):
    def test_it_ends_by_itself_once_its_tickets_are_finished(self):
        tickets = self.reports(NEEDED)
        outage = check_for_outage(self.service)
        self.assertEqual(end_finished_outages(), 0)
        for ticket in tickets[:-1]:
            Incident.objects.filter(pk=ticket.pk).update(status="resolved")
        # One ticket is still being worked on, so the problem is not over
        self.assertEqual(end_finished_outages(), 0)
        Incident.objects.filter(pk=tickets[-1].pk).update(status="closed")
        self.assertEqual(end_finished_outages(), 1)
        outage.refresh_from_db()
        self.assertIsNotNone(outage.ended_at)
        self.assertIsNone(outage.ended_by)
        self.assertEqual(list(open_outages()), [])
        self.assertEqual(end_finished_outages(), 0)

    def test_a_ticket_filed_during_the_outage_keeps_it_open(self):
        tickets = self.reports(NEEDED)
        check_for_outage(self.service)
        late = self.reports(1, minutes_ago=0)[0]
        for ticket in tickets:
            Incident.objects.filter(pk=ticket.pk).update(status="resolved")
        self.assertEqual(end_finished_outages(), 0)
        Incident.objects.filter(pk=late.pk).update(is_deleted=True)
        self.assertEqual(end_finished_outages(), 1)

    def test_an_old_unfinished_ticket_does_not_hold_the_banner_up(self):
        self.reports(1, minutes_ago=MINUTES * 10)
        tickets = self.reports(NEEDED)
        check_for_outage(self.service)
        for ticket in tickets:
            Incident.objects.filter(pk=ticket.pk).update(status="resolved")
        self.assertEqual(end_finished_outages(), 1)

    def test_an_announced_outage_stays_until_an_administrator_ends_it(self):
        announce_outage(self.admin, "The water is off in Moody Hall until noon.", self.service)
        self.assertEqual(end_finished_outages(), 0)
        self.assertEqual(open_outages().count(), 1)

    def test_a_banner_that_was_taken_down_does_not_come_back_on_the_same_tickets(self):
        self.reports(NEEDED)
        outage = check_for_outage(self.service)
        self.assertTrue(end_outage(outage, self.admin).succeeded)
        self.assertIsNone(check_for_outage(self.service))
        self.assertEqual(check_for_outages(), 0)
        # New tickets after it ended are a new problem, and enough of them open a new banner
        for number in range(NEEDED - 1):
            self.ticket(f"Again {number}")
        self.assertIsNone(check_for_outage(self.service))
        self.ticket("Again, the last one")
        again = check_for_outage(self.service)
        self.assertNotEqual(again.pk, outage.pk)
        self.assertEqual(Outage.objects.count(), 2)


class TheMinuteJobTests(OutageCase):
    def test_it_checks_every_service_and_opens_what_is_due(self):
        taps = Service.objects.create(name="Taps", owning_team=self.team)
        drains = Service.objects.create(name="Drains", owning_team=self.team)
        self.reports(NEEDED)
        self.reports(NEEDED, service=taps)
        self.reports(NEEDED - 1, service=drains)
        self.assertEqual(check_for_outages(), 2)
        self.assertEqual(sorted(outage.service.name for outage in open_outages()), ["Pipes", "Taps"])
        self.assertEqual(check_for_outages(), 0)

    def test_the_command_opens_and_ends_and_says_so(self):
        out = io.StringIO()
        call_command("escalate", stdout=out)
        self.assertNotIn("outage", out.getvalue())
        tickets = self.reports(NEEDED)
        out = io.StringIO()
        call_command("escalate", stdout=out)
        self.assertIn("1 outage banner(s) opened, 0 ended", out.getvalue())
        Incident.objects.filter(pk__in=[ticket.pk for ticket in tickets]).update(status="closed")
        out = io.StringIO()
        call_command("escalate", stdout=out)
        self.assertIn("0 outage banner(s) opened, 1 ended", out.getvalue())
        self.assertEqual(open_outages().count(), 0)


class AdministratorRulesTests(OutageCase):
    def test_an_administrator_announces_an_outage_for_a_service_or_for_none(self):
        outcome = announce_outage(self.admin, "  The water is off\n in Moody Hall   until noon. ", self.service)
        self.assertEqual((outcome.succeeded, outcome.messages), (True, ["The banner is now showing on every page."]))
        outage = Outage.objects.get()
        # The message is kept on one line with single spaces
        self.assertEqual((outage.service, outage.message, outage.created_by),
                         (self.service, "The water is off in Moody Hall until noon.", self.admin))
        self.assertFalse(outage.is_automatic)
        self.assertTrue(announce_outage(self.admin, "Planned maintenance tonight from ten.").succeeded)
        self.assertIsNone(Outage.objects.exclude(pk=outage.pk).get().service)
        # Announcements about no one service do not block each other
        self.assertTrue(announce_outage(self.admin, "The help desk is closed on Friday.").succeeded)

    def test_what_is_refused_when_announcing(self):
        shortest, longest = BANNER["message_min_characters"], BANNER["message_max_characters"]
        cases = [
            (self.lead, "The water is off in Moody Hall.", self.service, "Only an administrator can do this"),
            (self.admin, "", self.service, "Write the message the banner shows"),
            (self.admin, "   ", None, "Write the message the banner shows"),
            (self.admin, None, None, "Write the message the banner shows"),
            (self.admin, "x" * (shortest - 1), None, f"The message needs at least {shortest} characters"),
            (self.admin, "x" * (longest + 1), None, f"The message can be at most {longest} characters"),
        ]
        for by, message, service, sentence in cases:
            with self.subTest(sentence=sentence, message=message):
                self.assertEqual(announce_outage(by, message, service).messages, [sentence])
        self.assertEqual(Outage.objects.count(), 0)
        self.assertTrue(announce_outage(self.admin, "x" * longest).succeeded)

    def test_a_service_has_one_banner_at_a_time(self):
        announce_outage(self.admin, "The water is off in Moody Hall.", self.service)
        self.assertEqual(announce_outage(self.admin, "Another message for it.", self.service).messages,
                         ["Pipes already has an outage banner. Change its message or end it first."])
        # And the system does not open one on top of it
        self.reports(NEEDED)
        self.assertIsNone(check_for_outage(self.service))
        self.assertEqual(Outage.objects.count(), 1)

    def test_a_removed_service_cannot_get_a_banner(self):
        remove_service(self.service, self.admin)
        self.assertEqual(announce_outage(self.admin, "The water is off in Moody Hall.", self.service).messages,
                         ["Pipes was removed, so it cannot have an outage banner"])

    def test_the_message_of_any_open_banner_can_be_changed(self):
        self.reports(NEEDED)
        outage = check_for_outage(self.service)
        self.assertEqual(change_outage_message(outage, self.lead, "The team is on site now.").messages,
                         ["Only an administrator can do this"])
        self.assertEqual(change_outage_message(outage, self.admin, "short").messages,
                         [f"The message needs at least {BANNER['message_min_characters']} characters"])
        outcome = change_outage_message(outage, self.admin, "The team is on site now.")
        self.assertEqual(outcome.messages, ["The banner now shows the new message."])
        outage.refresh_from_db()
        # It is still the system's outage, so it still ends by itself
        self.assertEqual((outage.message, outage.created_by), ("The team is on site now.", None))

    def test_ending_keeps_the_outage_with_who_ended_it_and_when(self):
        self.reports(NEEDED)
        outage = check_for_outage(self.service)
        self.assertEqual(end_outage(outage, self.lead).messages, ["Only an administrator can do this"])
        before = timezone.now()
        outcome = end_outage(outage, self.admin)
        self.assertEqual(outcome.messages, ["The banner was taken down. The outage stays in the list as history."])
        outage.refresh_from_db()
        self.assertEqual(outage.ended_by, self.admin)
        self.assertGreaterEqual(outage.ended_at, before)
        self.assertEqual(Outage.objects.count(), 1)
        self.assertEqual(end_outage(outage, self.admin).messages, ["This outage has already ended"])
        self.assertEqual(change_outage_message(outage, self.admin, "The team is on site now.").messages,
                         ["This outage has ended. Announce a new one to show a banner again."])


class TheBannerTests(OutageCase):
    def test_no_outage_means_no_banner(self):
        for address in ("/", "/login/", "/services/"):
            self.assertNotContains(self.client.get(address), "outage-banner")

    def test_everybody_sees_it_signed_in_or_not(self):
        announce_outage(self.admin, "The water is off in Moody Hall until noon.", self.service)
        for address in ("/", "/login/", "/register/", "/services/"):
            with self.subTest(address=address, who="nobody signed in"):
                page = self.client.get(address)
                self.assertContains(page, "The water is off in Moody Hall until noon.")
                self.assertContains(page, "<strong>Pipes:</strong>")
        pages = [(self.reporter, "/incidents/form"), (self.reporter, "/profile/"), (self.ann, "/incidents/list"),
                 (self.lead, "/calendar/"), (self.admin, "/console/")]
        for user, address in pages:
            with self.subTest(address=address, who=user.first_name):
                self.client.force_login(user)
                self.assertContains(self.client.get(address), "The water is off in Moody Hall until noon.")

    def test_an_announcement_about_no_service_is_a_notice(self):
        announce_outage(self.admin, "The help desk is closed on Friday.")
        self.assertContains(self.client.get("/"), "<strong>Notice:</strong> The help desk is closed on Friday.")

    def test_every_open_outage_is_shown_and_an_ended_one_is_not(self):
        announce_outage(self.admin, "The water is off in Moody Hall until noon.", self.service)
        announce_outage(self.admin, "The help desk is closed on Friday.")
        page = self.client.get("/")
        self.assertContains(page, "The water is off in Moody Hall until noon.")
        self.assertContains(page, "The help desk is closed on Friday.")
        end_outage(Outage.objects.get(service=self.service), self.admin)
        page = self.client.get("/")
        self.assertNotContains(page, "The water is off in Moody Hall until noon.")
        self.assertContains(page, "The help desk is closed on Friday.")

    def test_what_an_administrator_types_cannot_become_part_of_the_page(self):
        announce_outage(self.admin, "The water is <b>off</b> & cold <script>alert(1)</script>")
        page = self.client.get("/")
        self.assertContains(page, "The water is &lt;b&gt;off&lt;/b&gt; &amp; cold &lt;script&gt;")
        self.assertNotContains(page, "<script>alert(1)</script>")


class TheConsoleTabTests(OutageCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def done(self, response):
        self.assertEqual(response.status_code, 204, getattr(response, "content", b"")[:400])
        self.assertEqual(response["X-Console-Done"], "1")

    def test_the_tab_lists_what_is_showing_and_what_ended(self):
        self.reports(NEEDED)
        by_the_system = check_for_outage(self.service)
        announce_outage(self.admin, "The help desk is closed on Friday.")
        ended = Outage.objects.create(service=None, message="The lifts were out of order.", created_by=self.admin,
                                      ended_at=timezone.now(), ended_by=self.admin)
        page = self.client.get("/console/?tab=outages")
        self.assertEqual(page.context["open_tab"], "outages")
        tab = next(tab for tab in page.context["tabs"] if tab["key"] == "outages")
        self.assertEqual((tab["label"], tab["count"]), ("Outages", 2))
        self.assertEqual(len(page.context["showing_outages"]), 2)
        self.assertEqual(list(page.context["ended_outages"]), [ended])
        for shown in ("The system", "No one service", "The lifts were out of order.", "Announce an outage",
                      f"/console/outages/{by_the_system.pk}/edit/", f"/console/outages/{by_the_system.pk}/end/",
                      f"{NEEDED} tickets are filed against a service within {MINUTES} minutes"):
            self.assertContains(page, shown)
        # An ended outage has no buttons
        self.assertNotContains(page, f"/console/outages/{ended.pk}/end/")

    def test_an_outage_that_ended_by_itself_says_so(self):
        tickets = self.reports(NEEDED)
        check_for_outage(self.service)
        Incident.objects.filter(pk__in=[ticket.pk for ticket in tickets]).update(status="closed")
        end_finished_outages()
        self.assertContains(self.client.get("/console/?tab=outages"), "Its tickets were finished")

    def test_the_dialog_announces_an_outage(self):
        dialog = self.client.get("/console/outages/add/")
        for shown in ("Announce an outage", "No one service", "Pipes", "Show the banner"):
            self.assertContains(dialog, shown)
        self.done(self.client.post("/console/outages/add/", {"service": self.service.pk,
                                                             "message": "The water is off in Moody Hall."}))
        outage = Outage.objects.get()
        self.assertEqual((outage.service, outage.message, outage.created_by),
                         (self.service, "The water is off in Moody Hall.", self.admin))
        self.done(self.client.post("/console/outages/add/", {"service": "", "message": "The help desk is closed."}))
        self.assertEqual(open_outages().count(), 2)

    def test_the_dialog_says_what_is_wrong_and_shows_no_banner(self):
        cases = [
            ({"service": "", "message": ""}, "Write the message the banner shows"),
            ({"service": "", "message": "short"}, f"The message needs at least {BANNER['message_min_characters']} characters"),
            ({"service": "", "message": "x" * (BANNER["message_max_characters"] + 1)},
             f"The message can be at most {BANNER['message_max_characters']} characters"),
        ]
        for posted, sentence in cases:
            with self.subTest(sentence=sentence):
                self.assertContains(self.client.post("/console/outages/add/", posted), sentence)
        announce_outage(self.admin, "The water is off in Moody Hall.", self.service)
        again = self.client.post("/console/outages/add/", {"service": self.service.pk, "message": "Another message."})
        self.assertContains(again, "Pipes already has an outage banner. Change its message or end it first.")
        self.assertEqual(Outage.objects.count(), 1)

    def test_the_dialog_changes_the_message(self):
        self.reports(NEEDED)
        outage = check_for_outage(self.service)
        address = f"/console/outages/{outage.pk}/edit/"
        self.assertContains(self.client.get(address), "Several people have reported a problem with Pipes.")
        self.assertContains(self.client.post(address, {"message": ""}), "Write the message the banner shows")
        self.done(self.client.post(address, {"message": "A pipe burst in Moody Hall. The team is on site."}))
        outage.refresh_from_db()
        self.assertEqual(outage.message, "A pipe burst in Moody Hall. The team is on site.")
        self.assertContains(self.client.get("/"), "A pipe burst in Moody Hall. The team is on site.")

    def test_the_dialog_ends_an_outage(self):
        self.reports(NEEDED)
        outage = check_for_outage(self.service)
        address = f"/console/outages/{outage.pk}/end/"
        dialog = self.client.get(address)
        for shown in ("End the outage for Pipes", "The banner leaves every page straight away.",
                      "The system opened this one.", "End outage"):
            self.assertContains(dialog, shown)
        self.done(self.client.post(address))
        outage.refresh_from_db()
        self.assertEqual(outage.ended_by, self.admin)
        self.assertNotContains(self.client.get("/"), "outage-banner")
        # It has ended, so there is nothing left to change or end
        self.assertEqual(self.client.get(address).status_code, 404)
        self.assertEqual(self.client.get(f"/console/outages/{outage.pk}/edit/").status_code, 404)

    def test_an_announcement_is_ended_under_its_own_title(self):
        announce_outage(self.admin, "The help desk is closed on Friday.")
        dialog = self.client.get(f"/console/outages/{Outage.objects.get().pk}/end/")
        self.assertContains(dialog, "End this announcement")
        self.assertNotContains(dialog, "The system opened this one.")

    def test_nobody_but_an_administrator_reaches_the_dialogs(self):
        announce_outage(self.admin, "The help desk is closed on Friday.")
        outage = Outage.objects.get()
        addresses = ("/console/outages/add/", f"/console/outages/{outage.pk}/edit/", f"/console/outages/{outage.pk}/end/")
        for user in (self.lead, self.ann, self.reporter):
            self.client.force_login(user)
            for address in addresses:
                with self.subTest(who=user.first_name, address=address):
                    self.assertEqual(self.client.post(address, {"message": "Changed by somebody else."}).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(addresses[0]).status_code, 302)
        outage.refresh_from_db()
        self.assertEqual((outage.message, outage.ended_at), ("The help desk is closed on Friday.", None))

    def test_the_notification_takes_an_administrator_to_the_tab(self):
        self.reports(NEEDED)
        check_for_outage(self.service)
        notification = Notification.objects.get(user=self.admin, event="outage")
        self.assertRedirects(self.client.get(f"/notifications/{notification.pk}/open/"), "/console/?tab=outages")
        self.client.force_login(self.lead)
        notification = Notification.objects.get(user=self.lead, event="outage")
        self.assertRedirects(self.client.get(f"/notifications/{notification.pk}/open/"), "/incidents/list")


class TheSettingsTests(OutageCase):
    def changed(self, name, value):
        settings = copy.deepcopy(SETTINGS)
        settings["outage_banner"][name] = value
        return problems_in(settings)

    def test_the_message_the_system_writes_must_name_the_service_once(self):
        sentence = ('"outage_banner" / "message_the_system_writes" must be text of at most 200 characters with '
                    '{service} once, where the name of the service goes')
        for wrong in ("There is a problem.", "{service} and {service} are down.", "{service} is down. " + "x" * 200,
                      "{service} is {down}.", 5):
            with self.subTest(value=wrong):
                self.assertEqual(self.changed("message_the_system_writes", wrong), [sentence])
        self.assertEqual(self.changed("message_the_system_writes", "{service} is down."), [])

    def test_the_numbers_are_checked(self):
        self.assertEqual(self.changed("tickets_on_one_service_that_open_an_outage", 1),
                         ['"outage_banner" / "tickets_on_one_service_that_open_an_outage" must be a whole number from 2 to 1000'])
        self.assertEqual(self.changed("minutes_those_tickets_are_filed_within", 0),
                         ['"outage_banner" / "minutes_those_tickets_are_filed_within" must be a whole number from 1 to 1440'])
        self.assertEqual(self.changed("message_min_characters", 400),
                         ['"outage_banner" / "message_min_characters" must be a whole number from 2 to 100'])

    def test_the_code_reads_the_file(self):
        self.assertEqual(outages.TICKETS_THAT_OPEN_AN_OUTAGE, NEEDED)
        self.assertEqual(outages.FILED_WITHIN, timedelta(minutes=MINUTES))
        self.assertEqual((outages.MIN_MESSAGE, outages.MAX_MESSAGE),
                         (BANNER["message_min_characters"], BANNER["message_max_characters"]))
