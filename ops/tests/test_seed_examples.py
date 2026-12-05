"""seed_examples adds finished example tickets and changes nothing real."""
import io

from django.core import mail
from django.core.management import call_command

from ops.management.commands.seed_examples import MARK
from ops.models import Incident, IncidentUpdate, Notification, Service, User
from ops.scheduling import active_ticket_count
from ops.tests.helpers import Campus


class SeedExamplesTests(Campus):
    def run_it(self):
        printed = io.StringIO()
        call_command("seed_examples", stdout=printed)
        return printed.getvalue()

    def test_it_adds_example_tickets_that_are_all_finished(self):
        self.assertIn("example tickets added", self.run_it())
        examples = Incident.objects.filter(description=MARK)
        self.assertGreater(examples.count(), 10)
        self.assertFalse(examples.exclude(status__in=["resolved", "closed"]).exists())
        self.assertFalse(examples.filter(is_unassigned_after_escalation=True).exists())

    def test_it_covers_this_month_and_the_three_before_so_this_month_and_all_time_differ(self):
        from ops.analytics import this_month, totals
        self.run_it()
        months = {(ticket.created_at.year, ticket.created_at.month)
                  for ticket in Incident.objects.filter(description=MARK)}
        self.assertEqual(len(months), 4)
        counted = totals(this_month())
        self.assertGreater(counted["tickets"], counted["tickets_in_period"])
        self.assertGreater(counted["tickets_in_period"], 0)

    def test_no_solver_loses_room_for_a_real_ticket(self):
        self.run_it()
        for solver in User.objects.filter(role="solver"):
            self.assertEqual(active_ticket_count(solver), 0, solver.email)

    def test_nobody_is_notified_or_emailed(self):
        self.run_it()
        self.assertEqual((Notification.objects.count(), len(mail.outbox)), (0, 0))

    def test_every_example_has_a_timeline_that_starts_with_its_creation(self):
        self.run_it()
        for ticket in Incident.objects.filter(description=MARK):
            first = IncidentUpdate.objects.filter(incident=ticket).order_by("created_at", "pk").first()
            self.assertEqual(first.update_type, "created", ticket.title)

    def test_running_it_again_replaces_its_own_examples_and_leaves_real_tickets_alone(self):
        real = self.ticket("A real leak")
        users, services = User.objects.count(), Service.objects.count()
        self.run_it()
        added = Incident.objects.filter(description=MARK).count()
        self.run_it()
        self.assertEqual(Incident.objects.filter(description=MARK).count(), added)
        self.assertTrue(Incident.objects.filter(pk=real.pk, title="A real leak").exists())
        self.assertEqual((User.objects.count(), Service.objects.count()), (users, services))
