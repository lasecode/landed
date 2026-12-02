"""One-tap login links sent on WhatsApp (sellers who signed up there have no password)."""
from django.conf import settings
from django.contrib.auth import login
from django.core import signing
from django.shortcuts import redirect
from django.urls import reverse
from django.contrib import messages

from .models import User

SALT = "landed.wa-login"
MAX_AGE = 15 * 60


def login_link(user: User) -> str:
    # last_login in the token makes it single-use: logging in changes it
    token = signing.dumps({"u": user.pk, "l": user.last_login.isoformat() if user.last_login else ""}, salt=SALT)
    return settings.PUBLIC_URL + reverse("wa_login", args=[token])


def wa_login(request, token):
    try:
        data = signing.loads(token, salt=SALT, max_age=MAX_AGE)
        user = User.objects.get(pk=data["u"], is_active=True)
    except (signing.BadSignature, User.DoesNotExist, KeyError):
        messages.error(request, "That login link has expired or was already used. Send “web” to Landed on WhatsApp for a new one.")
        return redirect("login")
    if data.get("l", "") != (user.last_login.isoformat() if user.last_login else ""):
        messages.error(request, "That login link was already used. Send “web” to Landed on WhatsApp for a new one.")
        return redirect("login")
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return redirect("overview")
