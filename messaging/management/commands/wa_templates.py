"""Submit Landed's message templates to a WhatsApp Business Account and subscribe this app to it.

Env WA_TEMPLATE_WABA=<WhatsApp Business Account ID>. Safe to re-run: templates that already exist
are only reported with their status. Prints one line per template; no secrets.
"""
import os
import re

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand

from messaging.whatsapp.templates import TEMPLATES

# The templates in use today (the two dedicated-account ones wait for Paystack DVA).
NAMES = ["landed_seller_alert", "landed_payout_sent", "landed_invoice", "landed_receipt", "landed_balance",
         "landed_reminder", "landed_credit", "landed_seller_unmatched", "landed_daily_summary"]

# Sample values Meta reviews the template with, in {{n}} order.
SAMPLES = {
    "landed_seller_alert": ["Chioma Eze", "₦25,000", "invoice INV-0042", "It reaches your bank by Thursday."],
    "landed_payout_sent": ["₦24,750", "Chioma Eze", "OPay", "https://landed.ng/app/payouts/"],
    "landed_invoice": ["Chioma", "Ada's Kitchen", "INV-0042", "₦25,000", "Jollof rice tray", "https://landed.ng/pay/abc123/"],
    "landed_receipt": ["Chioma", "Ada's Kitchen", "₦25,000", "INV-0042", "This invoice is now fully paid.", "https://landed.ng/r/abc123/"],
    "landed_balance": ["Chioma", "Ada's Kitchen", "₦10,000", "INV-0042", "₦15,000", "https://landed.ng/pay/abc123/"],
    "landed_reminder": ["Chioma", "Ada's Kitchen", "₦15,000", "INV-0042", "https://landed.ng/pay/abc123/"],
    "landed_credit": ["Chioma", "Ada's Kitchen", "₦25,000", "It has been applied to invoice INV-0042."],
    "landed_daily_summary": ["Tuesday 22 December", "₦186,000", "₦22,000", "₦164,000", "₦54,000"],
    "landed_seller_unmatched": ["₦25,000", "CHIOMA EZE", "https://landed.ng/app/payments/"],
}


class Command(BaseCommand):
    def out(self, msg):
        self.stdout.write(f"WA_TEMPLATES {msg}")

    def handle(self, **kw):
        waba = os.getenv("WA_TEMPLATE_WABA", "").strip()
        if not (waba and settings.WHATSAPP_TOKEN):
            return self.out("SKIP no WABA id or token")
        base = f"https://graph.facebook.com/{settings.WHATSAPP_API_VERSION}/{waba}"
        h = {"Authorization": f"Bearer {settings.WHATSAPP_TOKEN}"}

        r = httpx.post(f"{base}/subscribed_apps", headers=h, timeout=20)
        self.out(f"subscribe app: {'OK' if r.status_code < 400 else self.err(r)}")

        r = httpx.get(f"{base}/message_templates", headers=h, params={"limit": 100, "fields": "name,status,language"}, timeout=20)
        if r.status_code >= 400:
            return self.out(f"FAIL listing templates: {self.err(r)}")
        existing = {t["name"]: t.get("status") for t in r.json().get("data", [])}

        for name in NAMES:
            if name in existing:
                self.out(f"{name}: already there ({existing[name]})")
                continue
            body = TEMPLATES[name]
            count = len(set(re.findall(r"\{\{(\d+)\}\}", body)))
            payload = {
                "name": name, "language": settings.WHATSAPP_TEMPLATE_LANG, "category": "UTILITY",
                "components": [{"type": "BODY", "text": body,
                                "example": {"body_text": [SAMPLES[name][:count]]}}],
            }
            r = httpx.post(f"{base}/message_templates", headers=h, json=payload, timeout=20)
            self.out(f"{name}: {'submitted ' + r.json().get('status', '') if r.status_code < 400 else 'FAIL ' + self.err(r)}")

    @staticmethod
    def err(r):
        try:
            e = r.json().get("error", {})
            return f"{e.get('code')} {e.get('error_user_msg') or e.get('message')}"[:300]
        except ValueError:
            return f"HTTP {r.status_code}"
