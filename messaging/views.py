"""WhatsApp Cloud API webhook: verification handshake, seller commands, delivery statuses."""
from __future__ import annotations

import json
import logging

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from accounts.models import User

from . import bot, notify
from .models import Notification, WhatsAppContact
from .whatsapp.client import verify_signature

log = logging.getLogger("landed.whatsapp")


def handle_inbound(phone: str, text: str) -> str | None:
    WhatsAppContact.objects.update_or_create(phone=phone, defaults={"last_inbound_at": timezone.now()})
    user = User.objects.filter(phone=phone, is_active=True, business__isnull=False).select_related("business").first()
    if not user:
        # not a seller yet: maybe someone signing up on WhatsApp, maybe a customer replying
        from . import onboard

        with transaction.atomic():
            reply = onboard.handle(phone, text)
            if reply:
                notify.queue(None, phone, "text", [reply])
        return reply
    reply = None
    if _use_assistant(user, text):
        from assistant import agent
        from assistant.llm import LLMError

        try:
            with transaction.atomic():
                reply = agent.handle(user, text)
        except LLMError:
            log.exception("assistant unavailable; falling back to the menu")
        except Exception:
            log.exception("assistant failed; falling back to the menu")
    with transaction.atomic():
        if reply is None:
            reply = bot.handle(user, text)
        notify.queue(user.business, phone, "text", [reply])
    return reply


MENU_WORDS = {"menu", "hi", "hello", "start", "help", "0", "#", "*", "home", "web", "login", "log in", "dashboard",
              "link", "undo", "today", "yesterday", "week", "this week", "month", "this month", "last month",
              "summary", "report", "unpaid", "owe", "debtors", "stock", "products", "fees", "fees me",
              "fees customer", "delete my account", "delete account"}


def _use_assistant(user, text: str) -> bool:
    """Pro sellers chat with the AI; numbers, menu words and anyone mid-way through a menu flow stay on the menu."""
    from assistant.agent import _pending, enabled_for

    if not enabled_for(user.business):
        return False
    low = text.strip().lower()
    if _pending(user) is not None:
        return True  # a YES/NO for something the AI asked to do
    if low in MENU_WORDS or bot.choice(text) is not None:
        return False
    return not bot.in_flow(user.phone)


@csrf_exempt
def whatsapp_webhook(request):
    if request.method == "GET":
        q = request.GET
        if (q.get("hub.mode") == "subscribe" and settings.WHATSAPP_VERIFY_TOKEN
                and q.get("hub.verify_token") == settings.WHATSAPP_VERIFY_TOKEN):
            return HttpResponse(q.get("hub.challenge", ""))
        return HttpResponseForbidden("Verification failed")
    if request.method != "POST":
        return HttpResponse(status=405)
    if not verify_signature(request.body, request.headers.get("X-Hub-Signature-256")):
        return HttpResponseForbidden("Invalid signature")
    data = json.loads(request.body or b"{}")
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            for st in value.get("statuses", []):
                if st.get("status") in ("delivered", "read", "failed"):
                    Notification.objects.filter(wa_message_id=st.get("id")).update(
                        status=st["status"], error=json.dumps(st.get("errors", []))[:500] if st["status"] == "failed" else "")
            for msg in value.get("messages", []):
                kind = msg.get("type")
                text = None
                if kind == "text":
                    text = msg["text"]["body"]
                elif kind == "interactive":  # a tapped button or list choice
                    it = msg.get("interactive", {})
                    text = (it.get("button_reply") or it.get("list_reply") or {}).get("title")
                elif kind == "button":
                    text = (msg.get("button") or {}).get("text")
                try:
                    if text:
                        handle_inbound(msg["from"], text)
                    elif kind in ("audio", "voice", "image", "video", "document", "sticker"):
                        WhatsAppContact.objects.update_or_create(phone=msg["from"],
                                                                 defaults={"last_inbound_at": timezone.now()})
                        notify.queue(None, msg["from"], "text", [
                            "I can only read typed messages for now. Voice notes are coming soon 🙏 "
                            "Please type it, e.g. *sold 2 bags rice 90k cash*, or reply *menu*."])
                except Exception:  # never make Meta retry the whole batch
                    log.exception("bot failed on an inbound message")
    return JsonResponse({"ok": True})
