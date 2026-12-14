from urllib.parse import urlsplit

from django.conf import settings
from django.shortcuts import redirect
from django.urls import reverse


class RequirePhoneNumberMiddleware:
    """Require signed-in users with no phone number to complete their profile."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and not (user.phone or "").strip():
            allowed_paths = {
                reverse("edit_profile"),
                reverse("logout"),
                "/accounts/logout/",
            }
            if request.path_info not in allowed_paths and not self._is_static_path(request.path_info):
                return redirect("edit_profile")
        return self.get_response(request)

    @staticmethod
    def _is_static_path(path):
        for url in (settings.STATIC_URL, settings.MEDIA_URL):
            prefix = urlsplit(url).path
            if prefix and prefix != "/" and path.startswith(prefix):
                return True
        return False
