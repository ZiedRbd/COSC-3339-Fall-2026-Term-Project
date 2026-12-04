from django.db import models
from django.contrib.auth.models import AbstractUser
from django.utils import timezone


# Nothing is ever erased. Removing a user, a team, a service, a building
# or a ticket sets a flag on its row, so it leaves every list and dropdown
# while its history stays: is_active on User, Team, Service and Building,
# is_deleted on Incident. removed_at and removed_by on the same five
# tables record when it was removed and by whom.


# Anyone who can sign in. AbstractUser supplies username, password,
# first_name, last_name, and is_active. The email is also stored as the
# username so it acts as the login field.
class User(AbstractUser):
    email = models.EmailField(unique=True)
    role = models.CharField(max_length=20, default="reporter")
    created_at = models.DateTimeField(auto_now_add=True)
    bio = models.TextField(blank=True)
    # Profile picture. The database holds only the file's path under
    # MEDIA_ROOT; the image itself is a file in media/avatars/.
    avatar = models.ImageField(upload_to="avatars/", blank=True)
    # Set when an administrator removes this user: when, and by whom. Empty
    # while it is in use, and emptied again when it is restored.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )


    def __str__(self) -> str:
        return self.email


# A group that handles tickets, such as Plumbing or IT Support.
# The lead schedules the team's on-call shifts and can reassign its
# tickets. Lead is a column here, not a role value, so a user may lead
# any number of teams and finding a team's lead is one read of this row.
class Team(models.Model):
    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    lead = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="led_teams"
    )
    # False once the team is removed
    is_active = models.BooleanField(default=True)
    # Set when an administrator removes this team: when, and by whom. Empty
    # while it is in use, and emptied again when it is restored.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.name


# Join table between users and teams. A user can be on many teams and a
# team can have many users.
class TeamMember(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # The same user cannot be added to the same team twice
        unique_together = ["user", "team"]

    def __str__(self) -> str:
        return f"{self.user} in {self.team}"


# Something the campus supports, such as Wi-Fi or restroom plumbing.
# A service is usually owned by one team. It can have no team, in which
# case tickets filed against it cannot be assigned to a solver.
# Criticality describes the service; escalation uses the ticket's severity.
class Service(models.Model):
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    owning_team = models.ForeignKey(Team, on_delete=models.PROTECT, null=True, blank=True)
    # The team this service was moved off when that team handed its services
    # over. Restoring that team brings the service back to it. Empty for a
    # service that is with the team an administrator last chose for it.
    moved_from_team = models.ForeignKey(Team, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    criticality = models.CharField(max_length=20, default="medium")
    is_active = models.BooleanField(default=True)
    # Set when an administrator removes this service: when, and by whom. Empty
    # while it is in use, and emptied again when it is restored.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.name


# One place on campus a ticket can be about: a building, a residence
# hall or an apartment complex. A lookup table: the ticket form offers
# the active rows and a ticket points at one of them. aliases holds the
# short names people type, separated by commas, which the search in
# ops/buildings.py matches as well as the name.
class Building(models.Model):
    KIND_CHOICES = [
        ("campus", "Campus building"),
        ("residence", "Residence hall or apartments"),
    ]
    name = models.CharField(max_length=100, unique=True)
    aliases = models.CharField(max_length=200, blank=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="campus")
    is_active = models.BooleanField(default=True)
    # Set when an administrator removes this building: when, and by whom. Empty
    # while it is in use, and emptied again when it is restored.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


# A ticket filed by a user about a service. On creation it is routed to
# the team that owns the service and, when someone is on call, assigned
# to that solver. The escalation fields record where the ticket stands
# in its team's policy.
class Incident(models.Model):
    title = models.CharField(max_length=200)
    description = models.TextField()
    # Where on campus the problem is. Both optional. building points at
    # the campus list. building_typed is what reporters typed before that
    # list existed, kept so that no old ticket loses its location.
    building = models.ForeignKey(Building, on_delete=models.PROTECT, null=True, blank=True)
    building_typed = models.CharField(max_length=100, blank=True)
    room = models.CharField(max_length=50, blank=True)
    # An optional picture of the problem, added when the ticket is filed.
    # The database holds only the file's path under MEDIA_ROOT.
    photo = models.ImageField(upload_to="tickets/", blank=True)
    service = models.ForeignKey(Service, on_delete=models.PROTECT)
    reported_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="reported_incidents")
    assigned_to = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="assigned_incidents")
    assigned_team = models.ForeignKey(Team, on_delete=models.SET_NULL, null=True, blank=True)
    STATUS_CHOICES = [
        ("open", "Open"),
        ("assigned", "Assigned"),
        ("in_progress", "In Progress"),
        ("resolved", "Resolved"),
        ("closed", "Closed"),
    ]
    status = models.CharField(max_length=20,choices=STATUS_CHOICES, default="open")
    priority = models.CharField(max_length=20, default="medium")
    escalation_level = models.IntegerField(default=0)
    escalated_at = models.DateTimeField(null=True, blank=True)
    # When the wait at the current tier began: the moment the ticket was
    # given to its solver, by assignment, hand-out from the queue,
    # reassignment, reopening or escalation. The minute timer compares
    # now minus this against the tier's wait.
    escalation_timer_started_at = models.DateTimeField(null=True, blank=True)
    # True once every tier of the team's policy has run out, or the ticket
    # was escalated to administration when the team has that tier. The
    # ticket is then shown unassigned at the top of the list until the
    # lead hands it to someone.
    is_unassigned_after_escalation = models.BooleanField(default=False)
    sla_due_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    # Soft delete flag. Deleted tickets are hidden, never removed.
    is_deleted = models.BooleanField(default=False)
    # Set when this ticket is deleted: when, and by whom. Empty
    # while it is in use, and emptied again when it is restored.
    removed_at = models.DateTimeField(null=True, blank=True)
    removed_by = models.ForeignKey(
        "User", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # The reporter's score for the fix, 1 to 5, given once the ticket is resolved
    rating = models.PositiveSmallIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(rating__isnull=True) | models.Q(rating__gte=1, rating__lte=5),
                name="rating_is_one_to_five",
            )
        ]

    def __str__(self) -> str:
        return self.title

    @property
    def building_name(self) -> str:
        """The building's name from the campus list, or what was typed before the list existed."""
        return self.building.name if self.building_id else self.building_typed


# One entry on a ticket's timeline: creation, a status change, an edit,
# a comment, a note, or an assignment. Written by the system, never
# edited. old/new pairs record both sides of a change.
class IncidentUpdate(models.Model):
    incident = models.ForeignKey(Incident, on_delete=models.CASCADE)
    author = models.ForeignKey(User, on_delete=models.PROTECT)
    update_type = models.CharField(max_length=20, default="note")
    body = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    old_status = models.CharField(max_length=20, blank=True)
    new_status = models.CharField(max_length=20, blank=True)
    # Set on assignment and reassignment entries only
    old_assignee = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    new_assignee = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # Set on escalation entries only: the number of the tier the ticket
    # moved to. Empty when the policy ran out and no tier took it.
    escalated_to_tier = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        # Analytics count entries of one kind inside a span of time
        indexes = [models.Index(fields=["update_type", "created_at"])]

    def __str__(self) -> str:
        return f"Update on {self.incident}"


# One on-call shift. One solver covers a team between starts_at and
# ends_at. The interval is half open: the end instant belongs to the next
# shift. Only the team lead creates these. The primary takes tickets
# first; the secondary takes them once the primary holds three.
class Shift(models.Model):
    ON_CALL_ROLE_CHOICES = [
        ("primary", "Primary"),
        ("secondary", "Secondary"),
    ]
    team = models.ForeignKey(Team, on_delete=models.PROTECT, related_name="shifts")
    solver = models.ForeignKey(User, on_delete=models.PROTECT, related_name="shifts")
    on_call_role = models.CharField(max_length=10, choices=ON_CALL_ROLE_CHOICES, default="primary")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="scheduled_shifts")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["team", "starts_at"])]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")),
                name="shift_ends_after_it_starts",
            )
        ]

    def __str__(self) -> str:
        return f"{self.solver} {self.on_call_role} on call for {self.team}"


# One step of a team's escalation policy. Tier 1 is always the on-call
# solver who first got the ticket. Each later tier names a role (the team
# lead) or a user (one person on the team). When the person at a tier has
# not started work within wait_minutes, the ticket moves to the next
# tier. After the last tier the ticket is marked unassigned and the lead
# is notified. A lead can tick Administration on the policy page: that
# adds one more row, always the last, whose escalate_to is
# "administration". Nobody waits at it, so its wait_minutes is not used.
class EscalationTier(models.Model):
    ESCALATE_TO_CHOICES = [
        ("on_call", "The on-call solver"),
        ("lead", "The team lead"),
        ("user", "A specific person on the team"),
        ("administration", "Administration"),
    ]
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="escalation_tiers")
    tier_number = models.PositiveIntegerField()
    escalate_to = models.CharField(max_length=20, choices=ESCALATE_TO_CHOICES)
    # Only set when escalate_to is "user"
    escalate_to_user = models.ForeignKey(
        User, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # How long the person at this tier has before the ticket moves on
    wait_minutes = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["team", "tier_number"]
        constraints = [
            models.UniqueConstraint(fields=["team", "tier_number"], name="one_tier_per_number_per_team"),
            models.CheckConstraint(
                condition=models.Q(wait_minutes__isnull=True) | models.Q(wait_minutes__gt=0),
                name="tier_wait_is_positive",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.team} tier {self.tier_number}: {self.get_escalate_to_display()}"


# One message to one person about one ticket. The bell counts rows with
# no read_at. emailed_at is when the same message went out by email, and
# stays empty when the mail server refused it.
class Notification(models.Model):
    EVENT_CHOICES = [
        ("assigned", "Assigned to you"),
        ("escalated", "Escalated to you"),
        ("final_escalation", "Escalation ran out"),
        ("administration", "Escalated to administration"),
        ("queued", "Ticket is waiting in the queue"),
        ("work_started", "Work started on your ticket"),
        ("resolved", "Your ticket was resolved"),
        ("override", "Override on a ticket"),
        ("handover", "Handed over to you"),
        ("auditor_report", "Audit Report"),
        ("outage", "Outage banner"),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="notifications")
    incident = models.ForeignKey(Incident, on_delete=models.CASCADE, null=True, blank=True)
    event = models.CharField(max_length=20, choices=EVENT_CHOICES)
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)
    emailed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "read_at"])]

    def __str__(self) -> str:
        return f"{self.get_event_display()} for {self.user}"


# A problem that many people are reporting at once, or one that an
# administrator announces. While an outage is open, a banner on every
# page carries its message, to people who are signed in and to people
# who are not. The system opens one for a service by itself when enough
# tickets are filed against that service in a short time, and then
# created_by is empty. Ending an outage takes the banner down and keeps
# the row as history: ended_at says when, and ended_by is empty when it
# ended by itself.
class Outage(models.Model):
    # The service it is about. Empty for an announcement about no one service.
    service = models.ForeignKey(Service, on_delete=models.PROTECT, null=True, blank=True)
    message = models.CharField(max_length=300)
    started_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    ended_at = models.DateTimeField(null=True, blank=True)
    ended_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["-started_at"]
        constraints = [
            # A service has one banner at a time, even when two requests try to open one at the same moment
            models.UniqueConstraint(fields=["service"], condition=models.Q(ended_at__isnull=True),
                                    name="one_open_outage_per_service"),
        ]
        # Every page asks for the open ones
        indexes = [models.Index(fields=["ended_at"])]

    def __str__(self) -> str:
        return f"Outage: {self.service or 'announcement'}"

    @property
    def is_automatic(self) -> bool:
        """True when the system opened it, and no administrator did."""
        return self.created_by_id is None


# What the AI read from one photo a reporter sent with Snap and Report.
# It keeps the photo, what the AI suggested for the ticket form, and the
# two lines a solver reads on the ticket page. A suggested_service that
# is empty means there was no suggestion: the AI could not be reached,
# or it said the photo shows no problem. incident is filled in when the
# reporter files the ticket the photo belongs to, and stays empty for a
# photo that was read and never filed. A photo that shows no problem on
# campus is kept here and never put on a ticket.
class PhotoReading(models.Model):
    HAZARD_CHOICES = [
        ("none", "No hazard"),
        ("water_near_electricity", "Water near electricity"),
        ("smoke_or_burning", "Smoke or burning"),
        ("gas_smell", "A smell of gas"),
        ("exposed_wiring", "Exposed wiring"),
    ]
    reporter = models.ForeignKey(User, on_delete=models.PROTECT, related_name="photo_readings")
    # The photo after it was made smaller and stripped of its hidden data
    photo = models.ImageField(upload_to="tickets/")
    # The few words the reporter typed with the photo, if any
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # False when the AI said the photo shows no problem on campus. Such a photo is never put on a ticket.
    shows_a_campus_problem = models.BooleanField(default=True)
    suggested_title = models.CharField(max_length=200, blank=True)
    suggested_description = models.TextField(blank=True)
    suggested_service = models.ForeignKey(Service, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    suggested_severity = models.CharField(max_length=20, blank=True)
    hazard = models.CharField(max_length=30, choices=HAZARD_CHOICES, default="none")
    # True when the AI named a hazard and gave a lower severity, so our own rule raised it to critical
    raised_to_critical = models.BooleanField(default=False)
    # Written by the AI for the solver who is sent to look at the problem
    what_the_photo_shows = models.TextField(blank=True)
    what_to_check_first = models.TextField(blank=True)
    incident = models.OneToOneField(Incident, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="photo_reading")

    class Meta:
        ordering = ["-created_at"]
        # The limit on photos in an hour counts one reporter's recent rows
        indexes = [models.Index(fields=["reporter", "created_at"])]

    def __str__(self) -> str:
        return f"Photo read for {self.reporter}"
