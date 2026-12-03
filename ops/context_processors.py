"""Values every template can use."""
from typing import Any

from django.http import HttpRequest

from .json_settings import SETTINGS, picture_format_names
from .outages import open_outages


def notifications(request: HttpRequest) -> dict[str, Any]:
    """The signed-in user's unread notifications, newest first, for the bell in the nav."""
    if not request.user.is_authenticated:
        return {}
    # A deleted ticket's notifications leave the bell with it
    unread = request.user.notifications.filter(read_at__isnull=True).exclude(incident__is_deleted=True)
    return {"unread_count": unread.count(), "unread_notifications": unread[:SETTINGS["notifications"]["unread_shown_in_the_bell"]]}


def outages(request: HttpRequest) -> dict[str, Any]:
    """The outages whose banner shows at the top of every page, to people signed in and people who are not."""
    return {"open_outages": list(open_outages())}


def site_settings(request: HttpRequest) -> dict[str, Any]:
    """The settings from config/settings.json, so a page shows the same limits the server enforces."""
    return {"site_settings": SETTINGS, "profile_picture_formats_in_words": picture_format_names()}
