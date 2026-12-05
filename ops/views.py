from datetime import date, datetime, time, timedelta
from typing import Any

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import F, Prefetch, Q, QuerySet
from django.http import Http404, HttpRequest, HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_POST

from .access import can_edit_schedule_and_policy, can_override, is_admin
from .json_settings import SETTINGS
from .forms import AvatarForm, EscalationTierForm, IncidentForm, LoginForm, PhotoForm, RegisterForm, ShiftForm
from .lifecycle import ALLOWED_TRANSITIONS, STATUS_LABELS
from .models import (EscalationTier, Incident, IncidentUpdate, Notification, PhotoReading, Service, Shift, Team,
                     TeamMember, User)
from .notifications import notify, audit_report
from .outages import check_for_outage
from .scheduling import (MAX_ACTIVE_TICKETS, active_ticket_count, assign_all_waiting, assign_now,
                         assign_on_creation, assign_waiting, ensure_policy, is_lead, on_call_roster,
                         on_call_solvers, reassign,
                         validate_schedule, validate_secondary, who_is_on_call, who_is_secondary_on_call)
from .snap import attach_photo, is_set_up, read_photo, what_the_reporter_kept, what_was_filled_in
from .scheduling import take_over
from .timeline import log_event

def home(request: HttpRequest) -> HttpResponse:
    """Public landing page."""
    return render(request, "home.html")


def logout_view(request: HttpRequest) -> HttpResponse:
    """End the session and return to the home page."""
    logout(request)
    return redirect("home")


@never_cache
def login_page(request: HttpRequest) -> HttpResponse:
    """
    GET shows the login form. POST checks the email and password;
    on success the user is signed in and sent to the incident list,
    otherwise they return to the form with an error message.
    """
    if request.method == "POST":
        form = LoginForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data.get("email").lower()
            password = form.cleaned_data.get("password")
            # Returns the matching user, or None if the credentials are wrong
            user = authenticate(request, username=email, password=password)
            if user is not None:
                login(request, user)
                return redirect("incidents")
        messages.error(request, "Invalid email or password")
        return redirect("login")
    form = LoginForm()
    return render(request, "login.html", {"form": form})


def services(request: HttpRequest) -> HttpResponse:
    """
    List every team with its active services. The services are
    prefetched and attached to each team as `active_services` so the
    template can loop them without extra queries.
    """
    active_services = Prefetch(
        "service_set",
        queryset=Service.objects.filter(is_active=True),
        to_attr="active_services",
    )
    teams = Team.objects.filter(is_active=True).prefetch_related(active_services)
    return render(request, "services.html", {"teams": teams})


@never_cache
def register(request: HttpRequest) -> HttpResponse:
    """
    GET shows the registration form. POST validates it; on success the
    user is created with a hashed password and sent to the login page,
    otherwise the form is shown again with its errors.
    """
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            # create_user hashes the password before saving
            User.objects.create_user(
                username=form.cleaned_data["email"],
                email=form.cleaned_data["email"],
                password=form.cleaned_data["password"],
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
            )
            messages.success(request, "Account created. Please log in.")
            return redirect("login")
    else:
        form = RegisterForm()
    return render(request, "register.html", {"form": form})


@login_required
def landing(request: HttpRequest) -> HttpResponse:
    """Dashboard shown after sign in with links to file or view tickets."""
    return render(request, "incidents/landing.html")

ALLOWED_ROLES = ["solver", "auditor"]
@login_required
def incident_list(request: HttpRequest) -> HttpResponse:
    """
    Active incidents, newest first. Solvers see tickets assigned to any
    team they are on or lead. Reporters see their own on their profile.
    """
    # The full incident list is for solvers only. Reporters see their own
    # tickets on their profile page instead.
    if request.user.role not in ALLOWED_ROLES:
        return redirect("profile")
    team_ids = set(TeamMember.objects.filter(user=request.user).values_list("team_id", flat=True))
    led_ids = set(Team.objects.filter(lead=request.user, is_active=True).values_list("id", flat=True))
    # A ticket that was waiting for someone to come on call is picked up here.
    # Not for an auditor: an auditor reading the list changes nothing.
    if request.user.role != "auditor":
        for team in Team.objects.filter(id__in=team_ids | led_ids, is_active=True):
            assign_waiting(team)
    if(request.user.role != "auditor"):
        incidents = (
            Incident.objects.filter(is_deleted=False)
            .filter(Q(assigned_team_id__in=team_ids) | Q(assigned_team_id__in=led_ids))
            .select_related("service", "reported_by", "assigned_team", "assigned_to", "building")
            .order_by("-is_unassigned_after_escalation", "-created_at")
        )
    else:
        # An auditor reads every ticket on the system. A deleted ticket is off every list, this one too.
        incidents = (
            Incident.objects.filter(is_deleted=False)
            .select_related("service", "reported_by", "assigned_team", "assigned_to", "building")
            .order_by("-is_unassigned_after_escalation", "-created_at")
        )
        # An auditor can narrow the list to the tickets filed between two days
        date_search = _date_search(request)
        if date_search["problem"]:
            messages.error(request, date_search["problem"])
        incidents = incidents.filter(**date_search["filters"])
    with_administration = set(EscalationTier.objects.filter(
    team_id__in=team_ids | led_ids, escalate_to="administration").values_list("team_id", flat=True))
    # What each row of the list needs: the status buttons this user may press on it, and whether an
    # unassigned ticket ended at administration or with the policy running out
    for incident in incidents:
        incident.next_states = ALLOWED_TRANSITIONS.get(incident.status, [])
        incident.can_transition = _can_transition(request.user, incident)
        incident.to_administration = incident.assigned_team_id in with_administration
    if(request.user.role != "auditor"):
        services = set(Service.objects.filter(Q(owning_team__in=team_ids) | Q(owning_team__in=led_ids)).filter(is_active=True))
        # Teams whose policy ends with Administration, so an unassigned ticket says which way it ended
        
    else: 
        services = set(Service.objects.filter(is_active=True))
    return render(request, "incidents/list.html", {
        "incidents": incidents, "services": services,
        # Only an auditor searches by date. For everybody else this is empty and the page shows no search.
        "date_search": date_search if request.user.role == "auditor" else None,
    })


def _date_search(request: HttpRequest) -> dict[str, Any]:
    """
    The days an auditor asked for in the address, ?from=2026-12-01&to=2026-12-04,
    turned into what the incident list needs: the filters for the query,
    the two days as the page shows them again, and a sentence when what
    was typed cannot be used. Both days are included, and a day is a day
    on the site's own clock, not in UTC. Either day may be left out.
    """
    typed = {name: request.GET.get(name, "").strip() for name in ("from", "to")}
    days = {}
    for name, value in typed.items():
        try:
            days[name] = date.fromisoformat(value) if value else None
        except ValueError:
            return {"filters": {}, "from": "", "to": "", "searched": False, "words": "",
                    "problem": "Pick each day from the calendar, or type it as year, month and day"}
    first, last = days["from"], days["to"]
    if first and last and first > last:
        return {"filters": {}, "from": typed["from"], "to": typed["to"], "searched": False, "words": "",
                "problem": "The first day cannot be after the last day"}
    filters = {}
    if first:
        filters["created_at__gte"] = timezone.make_aware(datetime.combine(first, time.min))
    if last:
        # Up to, and not including, the first moment of the day after
        filters["created_at__lt"] = timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min))
    written = {name: f"{day:%b} {day.day}, {day.year}" for name, day in days.items() if day}
    if first and last:
        words = f"from {written['from']} to {written['to']}"
    elif first:
        words = f"from {written['from']} on"
    else:
        words = f"up to {written['to']}" if last else ""
    return {"filters": filters, "from": typed["from"], "to": typed["to"], "searched": bool(filters), "words": words,
            "problem": ""}

@login_required
def incident_form(request: HttpRequest) -> HttpResponse:
    """
    GET shows an empty ticket form. POST validates it and creates the
    incident, recording the signed-in user as the reporter. Solvers cannot
    file tickets; only reporters can.
    """
    if request.user.role in ("solver", "auditor"):
        messages.error(request, "Solvers cannot file tickets" if request.user.role == "solver"
                       else "Auditors cannot file tickets")
        return redirect("incidents")
    if request.method == "POST":
        form = IncidentForm(request.POST)
        if form.is_valid():
            # reported_by comes from the session, not the form
            service = form.cleaned_data["service"]
            incident = Incident.objects.create(
                title=form.cleaned_data["title"],
                description=form.cleaned_data["description"],
                building=form.cleaned_data["building"],
                room=form.cleaned_data["room"],
                service=service,
                priority=form.cleaned_data["priority"],
                reported_by=request.user,
                # Route the ticket to the team that owns the service
                assigned_team=service.owning_team,
            )
            team = service.owning_team
            created = f"Ticket created and routed to {team.name}" if team else "Ticket created"
            # A photo sent with Snap and Report goes on the ticket, and the timeline says what the AI suggested
            reading = attach_photo(incident, request.POST.get("photo_reading"))
            log_event(incident, request.user, "created",
                      f"{created}. {what_the_reporter_kept(reading, incident)}" if reading else created)
            # Hand the ticket to whoever is on call for that team right now
            assign_on_creation(incident)
            # Enough tickets against one service in a few minutes puts the outage banner up
            check_for_outage(service)
            messages.success(request, f"Ticket #{incident.pk} created")
            return redirect("incidents")
    else:
        form = IncidentForm()
    return render(request, "incidents/form.html", {
        "form": form, "snap_is_set_up": is_set_up(),
        # The photo already read for this form, kept when the form comes back with a mistake to fix
        "photo_reading": request.POST.get("photo_reading", ""),
    })


@login_required
@require_POST
def snap_photo(request: HttpRequest) -> JsonResponse:
    """
    Snap and Report: read the photo a reporter just chose on the ticket
    form and answer with what to put in the form. Nothing is filed here:
    the reporter still checks the form and submits it. The answer is
    JSON because the page asks for it in the background.
    """
    if request.user.role in ("solver", "auditor"):
        return JsonResponse({"filled": False, "message": "Only reporters can file tickets"}, status=403)
    form = PhotoForm(request.POST, request.FILES)
    if not form.is_valid():
        first_problem = next(iter(form.errors.values()))[0]
        return JsonResponse({"filled": False, "message": first_problem}, status=400)
    reading, problem = read_photo(request.user, form.cleaned_data["photo"], form.cleaned_data["note"])
    if problem:
        # A photo that could not be read still goes on the ticket. A photo of no problem does not.
        goes_on_the_ticket = reading is not None and reading.shows_a_campus_problem
        return JsonResponse({"filled": False, "message": problem,
                             "reading": reading.pk if goes_on_the_ticket else None})
    service = reading.suggested_service
    return JsonResponse({
        "filled": True, "message": what_was_filled_in(reading), "reading": reading.pk,
        "title": reading.suggested_title, "description": reading.suggested_description,
        "service": reading.suggested_service_id, "severity": reading.suggested_severity,
        # For the short summary under the photo: the service by name and the team the ticket will go to
        "service_name": service.name if service else "",
        "team": service.owning_team.name if service and service.owning_team else "",
    })


# A ticket is "not started" while Open or Assigned. Assignment is automatic,
# so the reporter keeps control of their own ticket until a solver actually
# starts work on it.
NOT_STARTED = ("open", "assigned")


def _can_edit(user: User, incident: Incident) -> bool:
    """
    The assigned solver always may; the reporter may until work starts.
    An auditor never may, also on a ticket the account filed or held
    before it was made an auditor.
    """
    if user.role == "auditor":
        return False
    if user.id == incident.assigned_to_id:
        return True
    return user.id == incident.reported_by_id and incident.status in NOT_STARTED


def _can_transition(user: User, incident: Incident) -> bool:
    """Only the solver the ticket is assigned to, or the lead of its team, moves it."""
    if user.role != "solver":
        return False
    if user.id == incident.assigned_to_id:
        return True
    return incident.assigned_team_id is not None and incident.assigned_team.lead_id == user.id


@login_required
@transaction.atomic
def incident_edit(request: HttpRequest, pk: int) -> HttpResponse:
    """
    GET shows the form pre-filled with the incident's current values.
    POST saves the changes and returns to the list. Returns 404 for an
    unknown or deleted incident. The ticket is locked while it is saved,
    so an edit cannot undo an escalation that happens at the same moment.
    """
    incident = get_object_or_404(Incident.objects.select_for_update(of=("self",)), pk=pk, is_deleted=False)
    if not _can_edit(request.user, incident):
        if request.user.id == incident.reported_by_id:
            messages.error(request, "A ticket being worked on can only be edited by its solver")
        else:
            messages.error(request, "Only the reporter or the assigned solver can edit this ticket")
        return redirect("incident_detail", pk=incident.pk)
    if request.method == "POST":
        # The service cannot be changed on edit; force the existing one.
        submitted = request.POST.copy()
        submitted["service"] = str(incident.service_id)
        form = IncidentForm(submitted, keep=incident.service, keep_building=incident.building)
        if form.is_valid():
            # Remember the old values so we can log exactly what changed.
            values_before = {
                "Title": incident.title,
                "Description": incident.description,
                "Building": incident.building_name or "none",
                "Room": incident.room or "none",
            }
            old_severity = incident.priority
            incident.title = form.cleaned_data["title"]
            incident.description = form.cleaned_data["description"]
            incident.building = form.cleaned_data["building"]
            incident.room = form.cleaned_data["room"]
            incident.priority = form.cleaned_data["priority"]
            incident.save()
            # Severity change is its own timeline tag
            if old_severity != incident.priority:
                log_event(incident, request.user, "severity",
                          f"Severity changed from {old_severity.title()} to {incident.priority.title()}")
            # One timeline entry per changed detail field, showing old to new
            values_after = {
                "Title": incident.title,
                "Description": incident.description,
                "Building": incident.building_name or "none",
                "Room": incident.room or "none",
            }
            for field in values_before:
                if values_before[field] != values_after[field]:
                    log_event(incident, request.user, "edit",
                              f"{field} changed from \"{values_before[field]}\" to \"{values_after[field]}\"")
            messages.success(request, f"Ticket #{incident.pk} updated")
            return redirect("incident_detail", pk=incident.pk)
    else:
        # Pre-fill the form with the current values
        form = IncidentForm(initial={
            "title": incident.title,
            "description": incident.description,
            "building": incident.building,
            "room": incident.room,
            "service": incident.service,
            "priority": incident.priority,
        }, keep=incident.service, keep_building=incident.building)
    return render(request, "incidents/form.html", {"form": form, "incident": incident})


@login_required
@transaction.atomic
def incident_delete(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Soft delete. Sets is_deleted so the ticket leaves the list while the
    row and its history are kept. Only responds to POST.
    """
    incident = get_object_or_404(Incident.objects.select_for_update(of=("self",)), pk=pk, is_deleted=False)
    # Solvers work tickets, they do not remove them. Only the reporter deletes.
    if request.user.role == "solver":
        messages.error(request, "Solvers cannot delete tickets")
        return redirect("incident_detail", pk=incident.pk)
    # An auditor reads every ticket and changes none
    if request.user.role == "auditor":
        messages.error(request, "Auditors cannot delete tickets")
        return redirect("incident_detail", pk=incident.pk)
    if not _can_access_incident(request.user, incident):
        messages.error(request, "You do not have access to that ticket")
        return redirect("profile")
    if incident.status not in NOT_STARTED:
        messages.error(request, "A ticket being worked on cannot be deleted")
        return redirect("incident_detail", pk=incident.pk)
    if request.method == "POST":
        incident.is_deleted = True
        # Who deleted it and when
        incident.removed_by = request.user
        incident.removed_at = timezone.now()
        incident.save()
        messages.success(request, f"Ticket #{incident.pk} deleted")
        # Its solver has room again for a ticket that was waiting, on any team they cover
        assign_all_waiting()
    return redirect("profile")

@login_required
def profile(request: HttpRequest) -> HttpResponse:
    """
    Show the logged-in user's profile: identity, a profile picture, an
    editable bio, and their incidents split into active, closed/resolved,
    and all filed. A POST saves the bio, or uploads or removes the picture
    when the form says so in its `action` field.
    """
    if request.method == "POST":
        user = request.user
        action = request.POST.get("action")
        # The file the user has now, if any, so it can be deleted once it is replaced
        old_name = user.avatar.name
        if action == "avatar":
            form = AvatarForm(request.POST, request.FILES, instance=user)
            if form.is_valid():
                form.save()
                if old_name:
                    user.avatar.storage.delete(old_name)
                messages.success(request, "Profile picture updated")
            else:
                messages.error(request, form.errors["avatar"][0])
        elif action == "remove_avatar":
            if old_name:
                user.avatar.delete(save=True)
                messages.success(request, "Profile picture removed")
        else:
            user.bio = request.POST.get("bio", "")
            user.save()
        return redirect("profile")
    team_ids = TeamMember.objects.filter(user=request.user).values_list("team_id", flat=True)
    # Tickets involving the user: ones they filed or ones on their team(s).
    involving = Incident.objects.filter(is_deleted=False).filter(
        Q(reported_by=request.user) | Q(assigned_team_id__in=team_ids)
    ).distinct()
    filed = Incident.objects.filter(reported_by=request.user, is_deleted=False)
    # Solvers see the teams they are on and who else is on each team.
    my_teams = []
    if request.user.role == "solver":
        for team in Team.objects.filter(teammember__user=request.user, is_active=True):
            team.members = [membership.user for membership in TeamMember.objects.filter(team=team, user__is_active=True)
                            .select_related("user")]
            my_teams.append(team)
    # Newest first, so each column reads in date order
    return render(request, "profile.html", {
        "active_incidents": involving.exclude(status__in=["resolved", "closed"]).order_by("-created_at"),
        "closed_incidents": involving.filter(status__in=["resolved", "closed"]).order_by("-created_at"),
        "filed_incidents": filed.order_by("-created_at"),
        "my_teams": my_teams,
    })


def _can_access_incident(user: User, incident: Incident) -> bool:
    """
    A user may work with an incident if they reported it, or they are a
    solver on the team it is assigned to, or they lead that team.
    """
    if incident.reported_by_id == user.id or user.role == "auditor":
        return True
    if user.role == "solver" and incident.assigned_team_id:
        if TeamMember.objects.filter(user=user, team_id=incident.assigned_team_id).exists():
            return True
        return Team.objects.filter(id=incident.assigned_team_id, lead=user).exists()
    return False


@login_required
@transaction.atomic
def incident_transition(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Move an incident to a new status. Only solvers may do this, and only
    along a transition the state machine allows. Every successful move is
    recorded as an IncidentUpdate row for the timeline. The ticket is locked
    while it changes, so the minute job cannot escalate it at the same moment.
    """
    incident = get_object_or_404(Incident.objects.select_for_update(of=("self",)), pk=pk, is_deleted=False)
    if not _can_access_incident(request.user, incident):
        messages.error(request, "You do not have access to that ticket")
        return redirect("incidents")

    if request.method != "POST":
        return redirect("incident_detail", pk=pk)

    if not _can_transition(request.user, incident):
        messages.error(request, "Only the solver assigned to this ticket, or the team lead, can change its status")
        return redirect("incident_detail", pk=pk)

    new_status = request.POST.get("new_status")
    old_status = incident.status

    # the move must be legal from the current state
    if new_status not in ALLOWED_TRANSITIONS.get(old_status, []):
        messages.error(request, f"Cannot move from {STATUS_LABELS.get(old_status, old_status)} to {STATUS_LABELS.get(new_status, new_status)}")
        return redirect("incident_detail", pk=pk)

    # Apply the change and log it to the timeline
    incident.status = new_status
    if new_status == "open":
        # Reopened: the old solver lets go, and it is assigned again below
        incident.assigned_to = None
    incident.save()
    log_event(
        incident, request.user, "status_change",
        f"Status changed from {STATUS_LABELS.get(old_status, old_status)} to {STATUS_LABELS.get(new_status, new_status)}",
        old_status=old_status, new_status=new_status,
    )
    if new_status == "open":
        assign_now(incident, request.user)
    elif new_status == "in_progress":
        notify(incident.reported_by, incident, "work_started",
               f"Work has started on your ticket #{incident.pk}, {incident.title}.")
    elif new_status == "resolved":
        notify(incident.reported_by, incident, "resolved",
               f"Your ticket #{incident.pk}, {incident.title}, was resolved.")
    if new_status in ("resolved", "closed"):
        # Its solver has room again for a ticket that was waiting, on any team they cover
        assign_all_waiting()
    messages.success(request, f"Ticket #{incident.pk} moved to {STATUS_LABELS.get(new_status, new_status)}")
    return redirect("incident_detail", pk=pk)



@xframe_options_sameorigin
@login_required
@never_cache
def incident_detail(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Show one incident with its full timeline. The timeline is every
    IncidentUpdate row for this ticket, oldest first.
    """
    
    incident = get_object_or_404(Incident, pk=pk, is_deleted=False)
    # An administrator may read any ticket, because the notification about a
    # full queue links to one. Reading is all it allows: every action on the
    # page checks access again without this exception.
    if not (_can_access_incident(request.user, incident) or request.user.is_superuser):
        messages.error(request, "You do not have access to that ticket")
        return redirect("incidents")
    # Opening a waiting ticket gives it another chance at a solver, unless an auditor opened it
    if (incident.status == "open" and incident.assigned_to_id is None and incident.assigned_team_id
            and request.user.role != "auditor"):
        if assign_waiting(incident.assigned_team):
            incident.refresh_from_db()
    timeline = (
        IncidentUpdate.objects.filter(incident=incident)
        .select_related("author", "new_assignee")
        .order_by("created_at")
    )
    incident.next_states = ALLOWED_TRANSITIONS.get(incident.status, [])
    team = incident.assigned_team
    # The lead may hand an active ticket to the primary or the secondary on
    # call right now, and to nobody else. Each one is listed with why they
    # can or cannot take it.
    reassign_targets = []
    if team is not None and is_lead(request.user, team) and incident.status not in ("resolved", "closed"):
        for role, person in (("primary", who_is_on_call(team)), ("secondary", who_is_secondary_on_call(team))):
            if person is not None:
                held = active_ticket_count(person)
                reassign_targets.append({
                    "solver": person, "role": role, "holds": person == incident.assigned_to,
                    # An override can give a solver more than the usual number, so the page says how many
                    "held": held, "full": held >= MAX_ACTIVE_TICKETS,
                })
    can_edit = _can_edit(request.user, incident)
    return render(request, "incidents/detail.html", {
        "incident": incident,
        "timeline": timeline,
        "reassign_targets": reassign_targets,
        "max_tickets": MAX_ACTIVE_TICKETS,
        "can_edit": can_edit,
        "can_transition": _can_transition(request.user, incident),
        # An administrator on any ticket, a lead on the tickets of their own teams
        "can_override": not incident.is_deleted and can_override(request.user, incident),
        # Solvers and the administrator see the team's side of the ticket: the alert when nobody took it,
        # and why it moved from one person to the next. A reporter sees only where the ticket stands.
        # The whole timeline, with tiers, reasons and overrides, for the people who run or audit the work.
        # A reporter reads the plainer version.
        "team_view": request.user.role in ("solver", "auditor") or request.user.is_superuser,
        # The administrator reads a ticket but is not part of it, so has nothing to post
        "can_comment": _can_access_incident(request.user, incident),
        # A ticket whose escalation ran out can be taken by a solver on its team
        "can_take": (incident.is_unassigned_after_escalation and incident.status == "open"
                     and incident.assigned_to_id is None and request.user.role == "solver"
                     and _can_access_incident(request.user, incident)),
        # What the AI read from the photo, for a ticket filed with Snap and Report
        "photo_reading": PhotoReading.objects.filter(incident=incident).first(),
        # Which way an unassigned ticket ended: at Administration, or with the policy running out
        "to_administration": (incident.is_unassigned_after_escalation and team is not None
                              and team.escalation_tiers.filter(escalate_to="administration").exists()),
    })


@login_required
def incident_comment(request: HttpRequest, pk: int) -> HttpResponse:
    """
    Add a comment to an incident. A reporter adds a comment, a solver adds
    a note. Both are stored as IncidentUpdate rows and shown in the timeline;
    neither side can edit the other's entries.
    """
    incident = get_object_or_404(Incident, pk=pk, is_deleted=False)
    if not _can_access_incident(request.user, incident):
        messages.error(request, "You do not have access to that ticket")
        return redirect("incidents")
    if request.method == "POST" and request.user.role != "auditor":
        body = request.POST.get("body", "").strip()
        longest = SETTINGS["tickets"]["comment_max_characters"]
        if len(body) > longest:
            messages.error(request, f"Comment is too long. The limit is {longest} characters")
            return redirect("incident_detail", pk=pk)
        if body:
            update_type = "solver_note" if request.user.role == "solver" else "comment"
            log_event(incident, request.user, update_type, body)
            messages.success(request, "Comment added")
    return redirect("incident_detail", pk=pk)


@login_required
def incident_reassign(request: HttpRequest, pk: int) -> HttpResponse:
    """
    A team lead hands the ticket to the primary or the secondary on call
    for its team right now. The form posts which one as `solver`; with
    none posted it is the first of them. POST only. The rules live in
    scheduling.reassign.
    """
    incident = get_object_or_404(Incident, pk=pk, is_deleted=False)
    if request.method == "POST":
        team = incident.assigned_team
        on_call = on_call_solvers(team) if team else []
        chosen = request.POST.get("solver")
        if chosen:
            new_solver = next((solver for solver in on_call if str(solver.pk) == chosen), None)
        else:
            new_solver = on_call[0] if on_call else None
        if chosen and new_solver is None and team and is_lead(request.user, team):
            problem = f"That person is not on call for {team.name} right now"
        else:
            problem = reassign(incident, new_solver, request.user)
        if problem:
            messages.error(request, problem)
        else:
            messages.success(request, f"Ticket #{incident.pk} reassigned to "
                                      f"{new_solver.first_name} {new_solver.last_name}")
    return redirect("incident_detail", pk=pk)


@login_required
@require_POST
@transaction.atomic
def incident_take(request: HttpRequest, pk: int) -> HttpResponse:
    """
    A solver takes a ticket whose escalation ran out and that nobody
    holds. The ticket is locked while it changes hands, so two solvers
    who press the button at the same moment cannot both get it. The
    rules live in scheduling.take_over.
    """
    incident = get_object_or_404(Incident.objects.select_for_update(of=("self",)), pk=pk, is_deleted=False)
    problem = take_over(incident, request.user)
    if problem:
        messages.error(request, problem)
    else:
        messages.success(request, f"Ticket #{incident.pk} is yours now")
    return redirect("incident_detail", pk=pk)


def _future_shifts(team: Team, on_call_role: str = "primary") -> QuerySet[Shift]:
    """Shifts of one role still running or yet to come, earliest first."""
    return (
        Shift.objects.filter(team=team, on_call_role=on_call_role, ends_at__gt=timezone.now())
        .select_related("solver").order_by("starts_at")
    )


def _schedule_problems(team: Team, shift: Shift, others: list[Shift]) -> list[str]:
    """
    What is wrong with the schedule once this shift joins the other
    future shifts of its role. Primary shifts must cover every hour;
    secondary shifts only have to respect their own limits.
    """
    if shift.on_call_role == "secondary":
        return validate_secondary(team, others + [shift])
    return validate_schedule(team, others + [shift])


def _schedule_page(request: HttpRequest, team: Team, form: ShiftForm, editing: Shift | None = None,
                   open_form: bool = False) -> HttpResponse:
    """The schedule page with both lists of upcoming shifts."""
    return render(request, "schedule.html", {
        "team": team, "form": form, "editing": editing, "open_form": open_form,
        "shifts": _future_shifts(team), "secondary_shifts": _future_shifts(team, "secondary"),
        # An administrator came here from the console. The team's lead came from the calendar.
        "back_to_console": is_admin(request.user) and not is_lead(request.user, team),
    })


def _solver_name(shift: Shift) -> str:
    return f"{shift.solver.first_name} {shift.solver.last_name}"


def _report_pickups(request: HttpRequest, count: int) -> None:
    """Tell whoever changed the schedule when the change handed out tickets that were waiting."""
    if count:
        messages.success(request, f"{count} waiting ticket{'s' if count != 1 else ''} assigned to the solver on call")


def _schedule_editors_only(request: HttpRequest, team: Team) -> HttpResponse | None:
    """
    The redirect that sends away somebody who may not edit this team's
    schedule, or None for the team's lead and for an administrator.
    """
    if can_edit_schedule_and_policy(request.user, team):
        return None
    messages.error(request, f"Only the lead of {team.name} or an administrator can edit its schedule")
    return redirect("profile")


@xframe_options_sameorigin
@login_required
def schedule(request: HttpRequest, team_id: int) -> HttpResponse:
    """
    One team's on-call schedule: the upcoming primary and secondary shifts
    and a form to add one. Only the team's lead and an administrator get
    in. A new shift is
    checked together with the rest of the future shifts of its role, so a
    gap or an overlap is refused with a message naming the day and the
    window.
    """
    team = get_object_or_404(Team, pk=team_id, is_active=True)
    denied = _schedule_editors_only(request, team)
    if denied:
        return denied
    if request.method == "POST":
        form = ShiftForm(team, request.POST)
        if form.is_valid():
            shift = form.save(commit=False)
            shift.team = team
            shift.created_by = request.user
            problems = _schedule_problems(team, shift, list(_future_shifts(team, shift.on_call_role)))
            if problems:
                for problem in problems:
                    messages.error(request, problem)
            else:
                shift.save()
                messages.success(request, "Secondary shift added" if shift.on_call_role == "secondary"
                                 else "Shift added")
                _report_pickups(request, assign_waiting(team, request.user))
                return redirect("schedule", team_id=team.pk)
    else:
        form = ShiftForm(team)
    return _schedule_page(request, team, form, open_form=request.method == "POST")


@xframe_options_sameorigin
@login_required
def shift_edit(request: HttpRequest, team_id: int, shift_id: int) -> HttpResponse:
    """Change one upcoming shift. Same checks as adding one."""
    team = get_object_or_404(Team, pk=team_id, is_active=True)
    shift = get_object_or_404(Shift, pk=shift_id, team=team)
    denied = _schedule_editors_only(request, team)
    if denied:
        return denied
    original_start, original_end = shift.starts_at, shift.ends_at
    if request.method == "POST":
        form = ShiftForm(team, request.POST, instance=shift)
        if form.is_valid():
            changed = form.save(commit=False)
            others = [other for other in _future_shifts(team, shift.on_call_role) if other.pk != shift.pk]
            # Moving a primary start or end moves the neighbouring shift's
            # boundary with it, so the schedule stays whole in one save.
            # Secondary shifts stand alone, so nothing else moves.
            moved = []
            primary = shift.on_call_role == "primary"
            if primary and changed.starts_at != original_start:
                shift_before = next((other for other in others if other.ends_at == original_start), None)
                if shift_before:
                    shift_before.ends_at = changed.starts_at
                    moved.append((shift_before, "ends"))
            if primary and changed.ends_at != original_end:
                shift_after = next((other for other in others if other.starts_at == original_end), None)
                if shift_after:
                    shift_after.starts_at = changed.ends_at
                    moved.append((shift_after, "starts"))
            problems = [f"That would leave {_solver_name(neighbour)} with no time on {timezone.localtime(neighbour.starts_at):%A}"
                        for neighbour, _ in moved if neighbour.ends_at <= neighbour.starts_at]
            if not problems:
                problems = _schedule_problems(team, changed, others)
            if problems:
                for problem in problems:
                    messages.error(request, problem)
            else:
                changed.save()
                for neighbour, edge in moved:
                    neighbour.save()
                    when = neighbour.ends_at if edge == "ends" else neighbour.starts_at
                    messages.info(request, f"{_solver_name(neighbour)}'s shift now {edge} at {timezone.localtime(when):%A %H:%M}")
                messages.success(request, "Shift updated")
                _report_pickups(request, assign_waiting(team, request.user))
                return redirect("schedule", team_id=team.pk)
    else:
        form = ShiftForm(team, instance=shift)
    return _schedule_page(request, team, form, editing=shift, open_form=True)


@xframe_options_sameorigin
@login_required
def shift_delete(request: HttpRequest, team_id: int, shift_id: int) -> HttpResponse:
    """
    Remove one upcoming shift. A primary shift stays if removing it would
    leave a hole in the cover; a secondary shift can always go.
    """
    team = get_object_or_404(Team, pk=team_id, is_active=True)
    shift = get_object_or_404(Shift, pk=shift_id, team=team)
    denied = _schedule_editors_only(request, team)
    if denied:
        return denied
    if request.method == "POST":
        problems = []
        if shift.on_call_role == "primary":
            problems = validate_schedule(team, [other for other in _future_shifts(team) if other.pk != shift.pk])
        if problems:
            for problem in problems:
                messages.error(request, problem)
        else:
            shift.delete()
            messages.success(request, "Shift removed")
    return redirect("schedule", team_id=team.pk)


@login_required
def calendar(request: HttpRequest) -> HttpResponse:
    """
    One week of on-call cover: a row per team, a column per day, and in
    each cell who covers which hours. Solvers see every team they are on
    or lead, and a lead gets a link to edit the schedule of the teams they
    lead. An administrator who is a solver gets that link on every row.
    Reporters have no schedule to look at and are sent to their profile.
    The week starts on Monday; ?start=YYYY-MM-DD picks another.
    """
    if request.user.role != "solver":
        messages.error(request, "The calendar is for solvers")
        return redirect("profile")
    today = timezone.localdate()
    # A start that is not a date, or is centuries away, falls back to this week
    try:
        first_day = date.fromisoformat(request.GET.get("start", ""))
    except ValueError:
        first_day = None
    if first_day is None or not date(2000, 1, 1) <= first_day <= date(2100, 1, 1):
        first_day = today - timedelta(days=today.weekday())
    days = [first_day + timedelta(days=offset) for offset in range(7)]
    week_start = timezone.make_aware(datetime.combine(first_day, time.min))
    week_end = week_start + timedelta(days=7)
    now = timezone.now()

    teams = (Team.objects.filter(Q(teammember__user=request.user) | Q(lead=request.user), is_active=True)
             .distinct().order_by("name"))
    team_rows = []
    for team in teams:
        # One list for each day of the week, holding what that day's cell shows for this team
        cells = [[] for _ in days]
        for shift in on_call_roster(team, week_start, week_end, on_call_role=None):
            # A shift can cross midnight, so clip it to each day it touches
            for day_position, day in enumerate(days):
                day_start = timezone.make_aware(datetime.combine(day, time.min))
                day_end = day_start + timedelta(days=1)
                if shift.starts_at < day_end and shift.ends_at > day_start:
                    begins = max(shift.starts_at, day_start)
                    ends = min(shift.ends_at, day_end)
                    end_label = "24:00" if ends == day_end else f"{timezone.localtime(ends):%H:%M}"
                    cells[day_position].append({
                        "when": f"{timezone.localtime(begins):%H:%M} to {end_label}",
                        "who": f"{shift.solver.first_name} {shift.solver.last_name}",
                        "secondary": shift.on_call_role == "secondary",
                        # Already over: shown greyed out, and not on the schedule page
                        "past": ends <= now,
                    })
        team_rows.append({"team": team, "cells": cells,
                          "can_edit": can_edit_schedule_and_policy(request.user, team)})

    return render(request, "calendar.html", {
        "days": days, "rows": team_rows, "today": today,
        "prev": (first_day - timedelta(days=7)).isoformat(),
        "next": (first_day + timedelta(days=7)).isoformat(),
    })


@xframe_options_sameorigin
@login_required
@transaction.atomic
def team_policy(request: HttpRequest, team_id: int) -> HttpResponse:
    """
    One team's escalation policy. Only the team's lead and an
    administrator get in. Tier 1 is always
    the on-call solver and cannot be removed, so a policy never has fewer
    than one tier; its wait can be changed. Every later tier can be
    changed in its row or removed, and a new tier is added at the end.
    Removing a tier renumbers the rest so they stay 1, 2, 3, and moves the
    tickets that were at or past it back one step so they keep their place.
    A checkbox under the table adds Administration as the last tier.
    """
    team = get_object_or_404(Team, pk=team_id, is_active=True)
    if not can_edit_schedule_and_policy(request.user, team):
        messages.error(request, f"Only the lead of {team.name} or an administrator can edit its escalation policy")
        return redirect("profile")
    if request.method == "POST":
        # One edit at a time per team, so two submissions never take the same tier number
        Team.objects.select_for_update().get(pk=team.pk)
    ensure_policy(team)
    policy_rows = list(team.escalation_tiers.select_related("escalate_to_user"))
    # Administration, when the lead ticked it, is the last row. Nobody waits
    # at it, so it has no form and is kept apart from the tiers people sit at.
    administration = next((policy_row for policy_row in policy_rows if policy_row.escalate_to == "administration"), None)
    tiers = [policy_row for policy_row in policy_rows if policy_row.escalate_to != "administration"]
    add_form = EscalationTierForm(team)
    refused_form = None
    action = request.POST.get("action") if request.method == "POST" else None
    if action in ("save", "remove"):
        # The tier whose button was pressed, looked for among this team's own tiers only,
        # so a posted number can never reach a tier of another team
        tier = next((candidate for candidate in tiers if str(candidate.pk) == request.POST.get("tier")), None)
        if tier is None:
            raise Http404("No such tier on this team")
    if action == "remove":
        if tier.tier_number == 1:
            messages.error(request, "Tier 1 is the on-call solver and cannot be removed: "
                                    "a policy needs at least one tier. Change its wait instead.")
        else:
            removed_number = tier.tier_number
            tier.delete()
            for number, remaining_tier in enumerate(team.escalation_tiers.all(), start=1):
                if remaining_tier.tier_number != number:
                    remaining_tier.tier_number = number
                    remaining_tier.save()
            # A ticket's level is the position of its tier, and every position from the removed one on moved up
            Incident.objects.filter(
                assigned_team=team, status="assigned", escalation_level__gte=removed_number - 1,
            ).update(escalation_level=F("escalation_level") - 1)
            messages.success(request, "Tier removed")
        return redirect("team_policy", team_id=team.pk)
    if action == "save":
        # Every row of the table is its own form, so its field names start with the tier's id
        form = EscalationTierForm(team, request.POST, instance=tier, prefix=f"t{tier.pk}")
        if form.is_valid():
            form.save()
            messages.success(request, f"Tier {tier.tier_number} saved")
            return redirect("team_policy", team_id=team.pk)
        refused_form = form
    if action == "administration":
        # The checkbox under the table: a ticked box arrives as "on", an unticked one does not arrive at all
        wanted = request.POST.get("administration") == "on"
        if wanted and administration is None:
            # Its wait is never read: nobody waits at administration
            EscalationTier.objects.create(team=team, tier_number=tiers[-1].tier_number + 1,
                                          escalate_to="administration", wait_minutes=1)
        elif not wanted and administration is not None:
            administration.delete()
        if wanted:
            messages.success(request, "Administration is now the last tier of this policy")
        else:
            messages.success(request, "Administration is no longer a tier of this policy")
        return redirect("team_policy", team_id=team.pk)
    if action == "add":
        add_form = EscalationTierForm(team, request.POST)
        if add_form.is_valid():
            tier = add_form.save(commit=False)
            tier.team = team
            tier.tier_number = tiers[-1].tier_number + 1
            if administration is not None:
                # Administration stays last: it steps down one place to make room
                administration.tier_number = tier.tier_number + 1
                administration.save()
            tier.save()
            messages.success(request, f"Tier {tier.tier_number} added")
            return redirect("team_policy", team_id=team.pk)
    tier_rows = []
    for tier in tiers:
        if refused_form is not None and refused_form.instance.pk == tier.pk:
            # Put the stored values back on the object: the row shows what was typed, the table what is saved
            tier.refresh_from_db()
            tier_rows.append((tier, refused_form))
        else:
            tier_rows.append((tier, EscalationTierForm(team, instance=tier, prefix=f"t{tier.pk}")))
    return render(request, "policy.html", {
        "team": team, "rows": tier_rows, "add_form": add_form, "next_number": tiers[-1].tier_number + 1,
        "has_administration": administration is not None,
        # The page says "you are notified" to the lead, and names the lead to an administrator
        "viewer_leads_team": is_lead(request.user, team),
    })


@login_required
def notification_open(request: HttpRequest, pk: int) -> HttpResponse:
    """Clicking a notification marks it read and opens its ticket."""
    notification = get_object_or_404(Notification, pk=pk, user=request.user)
    if notification.read_at is None:
        notification.read_at = timezone.now()
        notification.save()
    if notification.incident_id and not notification.incident.is_deleted:
        return redirect("incident_detail", pk=notification.incident_id)
    # A notification about an outage banner has no ticket. An administrator goes to where banners are managed.
    if notification.event == "outage" and request.user.is_superuser:
        return redirect(reverse("console") + "?tab=outages")
    return redirect("incidents" if request.user.role == "solver" else "profile")


@login_required
def notifications_read_all(request: HttpRequest) -> HttpResponse:
    """Clears the bell. POST only."""
    if request.method == "POST":
        request.user.notifications.filter(read_at__isnull=True).update(read_at=timezone.now())
    # Back to the page the bell was on, but never to another site
    previous_page = request.META.get("HTTP_REFERER", "")
    if url_has_allowed_host_and_scheme(previous_page, allowed_hosts={request.get_host()}):
        return redirect(previous_page)
    return redirect("home")

@login_required
def auditor_notify_admin(request: HttpRequest, pk: int) -> HttpResponse:
    """
    An auditor reports a ticket to the administrators. The note they
    typed is sent to every active administrator as a notification.
    Nothing on the ticket changes. POST only, and only for an auditor.
    """
    incident = get_object_or_404(Incident, pk=pk, is_deleted=False)
    if request.method == "POST" and request.user.role == "auditor":
        body = request.POST.get("body", "").strip()
        if not body:
            messages.error(request, "Write a note before sending the report")
            return redirect("incident_detail", pk=pk)
        longest = SETTINGS["auditor"]["report_max_characters"]
        if len(body) > longest:
            messages.error(request, f"Report is too long, please keep report to less than {longest} characters")
            return redirect("incident_detail", pk=pk)
        messages.success(request, "Your report was sent to the administrator")
        audit_report(request.user, incident, "auditor_report",
                    f"This is a report for ticket #{incident.pk}, {incident.title}, from auditor {request.user.get_full_name()}:\n\n{body}")
    return redirect("incident_detail", pk=pk)
