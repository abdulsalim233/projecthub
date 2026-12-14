from allauth.core.exceptions import ImmediateHttpResponse
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.shortcuts import redirect


class ProjectSocialAccountAdapter(DefaultSocialAccountAdapter):
    """Keep Google sign-in separate from existing password accounts."""

    def new_user(self, request, sociallogin):
        user = super().new_user(request, sociallogin)
        # Phone is collected on the required profile-completion page.
        user.phone = None
        return user

    def pre_social_login(self, request, sociallogin):
        if sociallogin.is_existing:
            return

        email = (sociallogin.user.email or "").strip()
        if not email:
            return

        user_model = get_user_model()
        if user_model.objects.filter(email__iexact=email).exists():
            messages.error(
                request,
                "We could not continue with this Google account. If you already have an account, sign in using its existing method.",
            )
            raise ImmediateHttpResponse(redirect("auth"))
