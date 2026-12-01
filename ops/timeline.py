"""Writing entries to a ticket's timeline."""
from .json_settings import SETTINGS
from .models import Incident, IncidentUpdate, User

# The reason given for an override or a removal is a sentence or two, not a report
MAX_REASON = SETTINGS["override_and_removal"]["reason_max_characters"]
# Long enough to be a word, so a stray key press is not a reason
MIN_REASON = SETTINGS["override_and_removal"]["reason_min_characters"]


def clean_reason(text: str | None) -> str:
    """A typed reason on one line: no line breaks, single spaces, nothing at either end. Empty when nothing was typed."""
    return " ".join((text or "").split())


def log_event(incident: Incident, author: User, update_type: str, body: str, old_status: str = "",
              new_status: str = "", old_assignee: User | None = None, new_assignee: User | None = None,
              escalated_to_tier: int | None = None) -> None:
    """
    Record one event on an incident's timeline. An escalation passes the
    number of the tier the ticket moved to, which the analytics count.
    """
    IncidentUpdate.objects.create(
        incident=incident, author=author, update_type=update_type, body=body,
        old_status=old_status, new_status=new_status,
        old_assignee=old_assignee, new_assignee=new_assignee, escalated_to_tier=escalated_to_tier
    )
