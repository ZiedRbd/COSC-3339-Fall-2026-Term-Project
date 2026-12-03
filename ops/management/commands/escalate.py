from typing import Any

from django.core.management.base import BaseCommand

from ops.outages import check_for_outages, end_finished_outages
from ops.scheduling import assign_all_waiting, escalate_due


# Moves every overdue ticket to the next tier of its team's policy, then
# hands waiting tickets to whoever on call has room. Last, it takes down
# the outage banners whose tickets are finished and puts one up for any
# service with enough new tickets. On the server a
# systemd timer runs this once a minute: see deploy/escalate.timer.
# Run by hand with: python manage.py escalate
class Command(BaseCommand):
    help = "Escalate overdue Assigned tickets and hand out tickets that are waiting"

    def handle(self, *args: Any, **options: Any) -> None:
        moved = escalate_due()
        assigned = assign_all_waiting()
        self.stdout.write(f"{moved} ticket(s) escalated, {assigned} waiting ticket(s) assigned")
        # Ending comes first, so a banner that just came down is not put back up by the same tickets
        ended = end_finished_outages()
        opened = check_for_outages()
        if opened or ended:
            self.stdout.write(f"{opened} outage banner(s) opened, {ended} ended")
