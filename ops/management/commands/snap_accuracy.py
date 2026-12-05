import json
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

import anthropic
from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError

from ops.models import Service
from ops.snap import AnswerNotUsable, apply_our_rules, ask_claude, is_set_up, prepare_photo

# The labelled photos: every photo has a row in labels.json saying what the right answer is
PHOTOS = Path(settings.BASE_DIR) / "evaluation" / "snap_photos"


# Sends every labelled photo to the real Claude API, the same way the
# ticket form does, and prints how many answers were right. Nothing is
# saved: no photo, no reading, no ticket. Each photo is one paid call to
# the API, so this is run by hand and never by the tests.
# Run with: python manage.py snap_accuracy
class Command(BaseCommand):
    help = "Run the labelled test photos through Snap and Report and print how many it gets right"

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("--presentation", action="store_true",
                            help="Only the photos marked for the presentation")

    def handle(self, *args: Any, **options: Any) -> None:
        if not is_set_up():
            raise CommandError("ANTHROPIC_API_KEY is not set in .env, so the photos cannot be sent")
        labels = json.loads((PHOTOS / "labels.json").read_text(encoding="utf-8"))
        if options["presentation"]:
            labels = [label for label in labels if label["for_the_presentation"]]
        services = list(Service.objects.filter(is_active=True).order_by("id"))

        # What was asked and what came out right, for each of the four things we score
        asked = {"service": 0, "severity": 0, "hazard": 0, "not a problem": 0}
        right = dict(asked)
        failed = 0
        for label in labels:
            with open(PHOTOS / label["file"], "rb") as stored:
                photo = prepare_photo(File(stored))
            try:
                answer = ask_claude(photo, "", services)
            except (anthropic.AnthropicError, AnswerNotUsable, ValueError, StopIteration) as error:
                failed += 1
                self.stdout.write(f"FAILED  {label['file']}: {type(error).__name__}")
                continue
            kept = apply_our_rules(answer, services)
            seen_as_a_problem = bool(answer.get("shows_a_campus_problem"))
            service = kept["suggested_service"].name if kept["suggested_service"] and seen_as_a_problem else "none"
            severity = kept["suggested_severity"] if seen_as_a_problem else "none"

            if not label["shows_a_campus_problem"]:
                checks = {"not a problem": not seen_as_a_problem}
            else:
                checks = {"service": service in label["accepted_services"]}
                if label["must_be_critical"]:
                    checks["hazard"] = severity == "critical"
                else:
                    checks["severity"] = severity in label["accepted_severities"]
            for what, is_right in checks.items():
                asked[what] += 1
                right[what] += is_right
            wrong = [what for what, is_right in checks.items() if not is_right]
            self.stdout.write(f"{'WRONG ' + ', '.join(wrong) if wrong else 'right'}  {label['file']}: "
                              f"{service}, {severity}")

        self.stdout.write("")
        self.stdout.write(f"Right service: {right['service']} of {asked['service']}")
        self.stdout.write(f"Severity within what a person would accept: {right['severity']} of {asked['severity']}")
        self.stdout.write(f"Hazards rated critical: {right['hazard']} of {asked['hazard']}")
        self.stdout.write(f"Photos of no problem refused: {right['not a problem']} of {asked['not a problem']}")
        if failed:
            self.stdout.write(f"Photos the API did not answer for: {failed}")
