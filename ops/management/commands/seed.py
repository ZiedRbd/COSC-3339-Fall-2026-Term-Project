from typing import Any

from django.core.management.base import BaseCommand

from ops.buildings import best_match
from ops.models import Building, User, Team, TeamMember, Service, Incident, EscalationTier
from ops.scheduling import assign_on_creation, ensure_policy
from ops.timeline import log_event

PASSWORD = "Demo!Pass1"


# Loads demo data. Safe to run more than once, existing rows are reused.
# Every account's email ends with its role, so it is obvious who is who:
# name.reporter@, name.solver@, name.leadsolver@, demo.admin@. All share
# one password. Creates six reporters, one administrator and ten solvers,
# three per team, two of them leads,
# and two dozen tickets in every state. Run with: python manage.py seed
# Follow with: python manage.py seed_shifts, which lays a week of cover and
# hands out every ticket that is still waiting.
class Command(BaseCommand):
    help = "Load demo teams, services, users (6 reporters + 10 solvers), and incidents"

    def handle(self, *args: Any, **options: Any) -> None:
        teams = {}
        for name, description in [
            ("Plumbing", "Water, drains, restrooms, and leaks"),
            ("Electrical", "Lighting, outlets, and power"),
            ("IT Support", "Wi-Fi, printing, and classroom technology"),
        ]:
            teams[name], _ = Team.objects.get_or_create(name=name, defaults={"description": description})

        # Every team starts with the same escalation policy: the on-call
        # solver has five minutes, then the lead has ten, then the ticket
        # is marked unassigned. Leads change it on the policy page.
        for team in teams.values():
            ensure_policy(team)

        services = {}
        for name, description, team, criticality in [
            ("Restroom Plumbing", "Leaks, clogs, and broken fixtures", "Plumbing", "high"),
            ("Water Fountains", "Fountains and bottle fillers", "Plumbing", "low"),
            ("Classroom Lighting", "Burned out or flickering lights", "Electrical", "medium"),
            ("Power Outlets", "Dead or damaged outlets", "Electrical", "medium"),
            ("Campus Wi-Fi", "Wireless connectivity in all buildings", "IT Support", "critical"),
            ("Printing", "Lab and library printers", "IT Support", "medium"),
            # No owning team on purpose: a ticket against it cannot be assigned
            ("Lost and Found", "Items turned in around campus", None, "low"),
        ]:
            services[name], _ = Service.objects.get_or_create(
                name=name, defaults={
                    "description": description, "owning_team": teams[team] if team else None, "criticality": criticality,
                }
            )

        def make_user(email: str, first_name: str, last_name: str, role: str, team: str | None = None) -> User:
            user = User.objects.filter(email=email).first()
            if not user:
                user = User.objects.create_user(
                    username=email, email=email, password=PASSWORD,
                    first_name=first_name, last_name=last_name,
                )
            user.role = role
            user.save()
            if team:
                TeamMember.objects.get_or_create(user=user, team=teams[team])
            return user

        # Six reporters, including the demo account used for the submission login
        reporters = [
            make_user("demo.reporter@campusdesk.edu", "Demo", "User", "reporter"),
            make_user("maria.lopez.reporter@campusdesk.edu", "Maria", "Lopez", "reporter"),
            make_user("james.chen.reporter@campusdesk.edu", "James", "Chen", "reporter"),
            make_user("aisha.khan.reporter@campusdesk.edu", "Aisha", "Khan", "reporter"),
            make_user("tom.rivera.reporter@campusdesk.edu", "Tom", "Rivera", "reporter"),
            make_user("drmichaelsreporter@campusdesk.edu", "Doctor", "Michaels", "reporter"),
        ]

        # Three solvers on each team. Pat leads Plumbing and Electrical and
        # takes Plumbing shifts. Maya leads IT Support from outside any team,
        # so she takes no shifts. One lead on the rota and one off it is what
        # the sprint roster asks for.
        members = {
            "Plumbing": [
                make_user("pat.diaz.leadsolver@campusdesk.edu", "Pat", "Diaz", "solver", "Plumbing"),
                make_user("emma.walsh.solver@campusdesk.edu", "Emma", "Walsh", "solver", "Plumbing"),
                make_user("ben.carter.solver@campusdesk.edu", "Ben", "Carter", "solver", "Plumbing"),
            ],
            "Electrical": [
                make_user("sam.okoro.solver@campusdesk.edu", "Sam", "Okoro", "solver", "Electrical"),
                make_user("omar.haddad.solver@campusdesk.edu", "Omar", "Haddad", "solver", "Electrical"),
                make_user("jack.miller.solver@campusdesk.edu", "Jack", "Miller", "solver", "Electrical"),
            ],
            "IT Support": [
                make_user("lee.nguyen.solver@campusdesk.edu", "Lee", "Nguyen", "solver", "IT Support"),
                make_user("nina.park.solver@campusdesk.edu", "Nina", "Park", "solver", "IT Support"),
                make_user("drmichaelssolver@campusdesk.edu", "Doctor", "Michaels", "solver", "IT Support"),
            ],
        }
        maya = make_user("maya.ortiz.leadsolver@campusdesk.edu", "Maya", "Ortiz", "solver")

        # The administrator hears about a team's second waiting ticket and
        # every one after it. Signs in to the site like anyone else; it has
        # no access to the Django admin.
        admin = make_user("demo.admin@campusdesk.edu", "Demo", "Admin", "reporter")
        admin.is_superuser = True
        admin.save()
        for team_name, lead in [
            ("Plumbing", members["Plumbing"][0]),
            ("Electrical", members["Plumbing"][0]),
            ("IT Support", maya),
        ]:
            teams[team_name].lead = lead
            teams[team_name].save()

        # Two dozen tickets across every service, reporter and state.
        # (reporter_index, title, service, severity, building, room, final_status)
        tickets = [
            (0, "Sink leaking in Moody 2nd floor restroom", "Restroom Plumbing", "high", "Moody", "214", "open"),
            (1, "Water fountain not working", "Water Fountains", "low", "Trustee", "1st floor", "assigned"),
            (1, "Lights flickering in room 114", "Classroom Lighting", "medium", "Fleck", "114", "in_progress"),
            (2, "Hallway lights out", "Classroom Lighting", "high", "Holy Cross", "East wing", "resolved"),
            (2, "Outlet sparked in dorm lounge", "Power Outlets", "high", "Teresa Hall", "Lounge", "closed"),
            (3, "Dead outlets along back wall", "Power Outlets", "medium", "Fleck", "203", "open"),
            (3, "No Wi-Fi in the library basement", "Campus Wi-Fi", "critical", "Library", "Basement", "in_progress"),
            (0, "Wi-Fi drops every few minutes", "Campus Wi-Fi", "high", "Moody", "301", "assigned"),
            (1, "Printer jammed in lab 3", "Printing", "low", "Library", "Lab 3", "resolved"),
            (2, "Printer out of toner", "Printing", "low", "Trustee", "Copy room", "open"),
            (4, "Toilet overflowing in Doyle 1st floor", "Restroom Plumbing", "critical", "Holy Cross", "108", "in_progress"),
            (4, "Bottle filler dripping nonstop", "Water Fountains", "low", "Fleck", "2nd floor", "closed"),
            (5, "Projector outlet dead in lecture hall", "Power Outlets", "high", "Moody", "Auditorium", "assigned"),
            (5, "Office Wi-Fi unreachable since Monday", "Campus Wi-Fi", "high", "Fleck", "310", "open"),
            (5, "Classroom lights stay on all night", "Classroom Lighting", "low", "Holy Cross", "210", "resolved"),
            (0, "Shower drain clogged in Teresa Hall", "Restroom Plumbing", "medium", "Teresa Hall", "2B", "closed"),
            (3, "Lab printer prints blank pages", "Printing", "medium", "Library", "Lab 1", "assigned"),
            (2, "Hand dryer sparks when used", "Power Outlets", "critical", "Trustee", "Restroom 2", "in_progress"),
            (4, "Fountain water tastes metallic", "Water Fountains", "medium", "Holy Cross", "Gym hall", "open"),
            (1, "Wi-Fi login page never loads", "Campus Wi-Fi", "medium", "Library", "3rd floor", "resolved"),
            (0, "Lost my wallet near the gym", "Lost and Found", "low", "Rec Center", "Lobby", "open"),
            (3, "Found a set of keys in Fleck", "Lost and Found", "low", "Fleck", "Front desk", "open"),
            (5, "Emergency light flickering in stairwell", "Classroom Lighting", "high", "Moody", "Stairwell B", "assigned"),
            (4, "Printer queue stuck for the whole lab", "Printing", "high", "Trustee", "Lab 2", "open"),
        ]

        labels = dict(Incident.STATUS_CHOICES)
        # The campus list arrives with the migrations; each ticket points at one of its buildings
        campus = list(Building.objects.filter(is_active=True))

        def path_to(target: str) -> list[str]:
            """The ordered list of statuses to reach target from open."""
            order = ["open", "assigned", "in_progress", "resolved", "closed"]
            return order[1:order.index(target) + 1]

        for ticket_position, (reporter_position, title, service_name, severity, building, room, final) in enumerate(tickets):
            service = services[service_name]
            team = service.owning_team
            incident, created = Incident.objects.get_or_create(
                title=title,
                defaults={
                    "description": f"Reported issue: {title.lower()}.",
                    "service": service,
                    "reported_by": reporters[reporter_position],
                    "assigned_team": team,
                    "priority": severity,
                    "building": best_match(building, campus),
                    "room": room,
                },
            )
            if not created:
                continue
            routed = f" and routed to {team.name}" if team else ""
            log_event(incident, reporters[reporter_position], "created", f"Ticket created{routed}")
            if final == "open":
                # Exactly what happens to a real ticket: nobody on call yet, so it
                # waits. seed_shifts hands it out once the week is covered.
                assign_on_creation(incident)
                continue
            # Walk the ticket to its final status as one of the team's solvers
            solver = members[team.name][ticket_position % 3]
            incident.assigned_to = solver
            incident.save()
            log_event(incident, reporters[reporter_position], "assignment",
                      f"Assigned to {solver.first_name} {solver.last_name}, on call for {team.name}",
                      new_assignee=solver)
            for status in path_to(final):
                prev = incident.status
                incident.status = status
                incident.save()
                log_event(incident, solver, "status_change",
                          f"Status changed from {labels[prev]} to {labels[status]}",
                          old_status=prev, new_status=status)

        self.stdout.write(self.style.SUCCESS(
            f"Seeded: {Team.objects.count()} teams, {EscalationTier.objects.count()} escalation tiers, "
            f"{Service.objects.count()} services, "
            f"{User.objects.filter(role='reporter', is_superuser=False).count()} reporters, "
            f"{User.objects.filter(is_superuser=True).count()} administrator, "
            f"{User.objects.filter(role='solver').count()} solvers, "
            f"{Incident.objects.count()} incidents"
        ))
