"""Who may do what."""
from django.contrib.auth.models import AnonymousUser

from .models import Incident, Team, User
from .scheduling import is_lead, team_for


def is_admin(user: User | AnonymousUser | None) -> bool:
    """An administrator: an active account with the superuser flag."""
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_superuser)


def can_edit_schedule_and_policy(user: User | AnonymousUser | None, team: Team) -> bool:
    """
    An administrator may edit the on-call schedule and the escalation
    policy of any team. A team's lead may edit those of the teams they
    lead and no others. Nobody else may edit either.
    """
    if is_admin(user):
        return True
    return bool(user is not None and user.is_authenticated and user.is_active and is_lead(user, team))


def can_override(user: User | AnonymousUser | None, incident: Incident) -> bool:
    """
    An administrator may override any ticket. The lead of the team a
    ticket goes to may override that team's tickets and no others.
    Nobody else may override anything.
    """
    if is_admin(user):
        return True
    if user is None or not user.is_authenticated or not user.is_active or user.role != "solver":
        return False
    team = team_for(incident)
    return team is not None and team.lead_id == user.pk
