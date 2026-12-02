"""Sign up for Landed entirely on WhatsApp: business name, your name, bank, account number, confirm, terms.

The message comes from the seller's own WhatsApp number, so WhatsApp has already proved they own it:
that number becomes their login, with no password. Typing "web" later gets a one-tap login link.
"""
from __future__ import annotations

import re

from django.conf import settings
from django.db import transaction

from accounts.models import Business, User
from payments.models import Customer
from payments.providers import get_provider
from payments.services.invoicing import InvoiceError, set_payout_account

from .bot import _go, _session, choice

QUICK_BANKS = [("OPay", ["opay", "paycom"]), ("PalmPay", ["palmpay"]), ("Moniepoint", ["moniepoint"]),
               ("Kuda", ["kuda"]), ("GTBank", ["guaranty trust", "gtbank"]), ("Access Bank", ["access bank"]),
               ("First Bank", ["first bank"]), ("UBA", ["united bank for africa"]), ("Zenith Bank", ["zenith"])]
START_WORDS = {"hi", "hello", "hey", "start", "join", "signup", "sign up", "register", "landed", "set up",
               "setup", "get started"}
CANCEL = "\n\nReply *0* to start again."


def wants_to_join(text: str) -> bool:
    t = re.sub(r"[^a-z ]", "", text.lower()).strip()
    return t in START_WORDS or "landed" in t or "set up" in t or "sign up" in t or "join" in t


def _bank_menu() -> str:
    lines = "\n".join(f"{n}. {name}" for n, (name, _) in enumerate(QUICK_BANKS, 1))
    return f"Which bank should your money land in? Reply with a number:\n\n{lines}\n\nOr type your bank's name."


def _find_banks(text: str):
    banks = get_provider().list_banks()
    c = choice(text)
    if c and 1 <= c <= len(QUICK_BANKS):
        keys = QUICK_BANKS[c - 1][1]
    else:
        keys = [text.strip().lower()]
    return [b for b in banks if any(k in b.name.lower() for k in keys)]


def handle(phone: str, text: str) -> str | None:
    """Reply to someone who isn't a Landed seller yet. Returns None to stay quiet."""
    s = _session(phone)
    t = text.strip()
    if not s.state.startswith("ob_"):
        if not wants_to_join(t):
            biz = Customer.objects.filter(phone=phone).select_related("business").order_by("-created_at").first()
            if biz:
                return (f"Hi! This is Landed, the payment service {biz.business.name} uses to confirm transfers. "
                        f"For questions about your order, please message {biz.business.name} directly.\n\n"
                        "Want to use Landed for your own business? Reply *join*.")
            return None if t.lower() in {"ok", "okay", "thanks", "thank you"} else (
                "Hi, this is *Landed* 👋 We confirm every bank transfer for you and tell you and your customer on "
                "WhatsApp. No more fake alerts.\n\nReply *join* to set up your business. It takes about 2 minutes.")
        _go(s, "ob_biz")
        return ("Welcome to *Landed* 👋\nLet's set up your business. It takes about 2 minutes, and it's free "
                "until money lands.\n\nWhat's your business called?" + CANCEL)

    if t == "0":
        _go(s, "ob_biz")
        return "Okay, starting again. What's your business called?"
    d = dict(s.data)

    if s.state == "ob_biz":
        if len(t) < 2 or len(t) > 120:
            return "Please type your business name (for example *Adaeze Foods*)."
        d["business"] = t
        _go(s, "ob_name", **d)
        return f"Great, *{t}*. And what's your name?"

    if s.state == "ob_name":
        if len(t) < 2 or len(t) > 120:
            return "Please type your name."
        d["name"] = t
        _go(s, "ob_bank", **d)
        return f"Nice to meet you, {t.split()[0]}.\n\n" + _bank_menu()

    if s.state == "ob_bank":
        try:
            hits = _find_banks(t)
        except Exception:  # noqa: BLE001
            return "I couldn't load the bank list just now. Please try again in a minute."
        if not hits:
            return "I couldn't find that bank. " + _bank_menu()
        if len(hits) > 1 and not choice(t):
            opts = hits[:8]
            d["bank_opts"] = [[b.code, b.name] for b in opts]
            _go(s, "ob_bank_pick", **d)
            return "Which one?\n\n" + "\n".join(f"{n}. {b.name}" for n, b in enumerate(opts, 1))
        d["bank_code"], d["bank_name"] = hits[0].code, hits[0].name
        _go(s, "ob_acct", **d)
        return f"*{hits[0].name}*. What's your 10-digit account number?"

    if s.state == "ob_bank_pick":
        opts = d.get("bank_opts") or []
        c = choice(t)
        if not c or not 1 <= c <= len(opts):
            return "Reply with the number of your bank from the list."
        d["bank_code"], d["bank_name"] = opts[c - 1]
        _go(s, "ob_acct", **d)
        return f"*{d['bank_name']}*. What's your 10-digit account number?"

    if s.state == "ob_acct":
        num = re.sub(r"\D", "", t)
        if len(num) != 10:
            return "Account numbers have 10 digits. Please type it again."
        try:
            name = get_provider().resolve_account(num, d["bank_code"])
        except Exception:  # noqa: BLE001
            return ("The bank couldn't find that account. Check the number and type it again, "
                    "or reply *0* to start again.")
        d["account"], d["account_name"] = num, name
        _go(s, "ob_confirm", **d)
        return (f"The bank says this account belongs to:\n\n*{name}*\n{d['bank_name']} ••{num[-4:]}\n\n"
                "Is this you?\n1. Yes, that's me\n2. No, change it")

    if s.state == "ob_confirm":
        c = choice(t)
        if c == 2:
            _go(s, "ob_bank", **{k: d[k] for k in ("business", "name")})
            return "No problem. " + _bank_menu()
        if c != 1:
            return "Reply *1* if the name is yours, or *2* to change the account."
        _go(s, "ob_terms", **d)
        return ("Last step. Landed collects payments for you through Paystack and sends them to your account. "
                f"We charge {settings.LANDED_FEE_PERCENT:g}% only when money lands.\n\n"
                f"Terms and privacy: {settings.TERMS_URL}\n\n1. I agree, set me up\n2. Not now")

    if s.state == "ob_terms":
        c = choice(t)
        if c == 2:
            _go(s, "menu")
            return "Okay. Reply *join* any time to finish setting up."
        if c != 1:
            return "Reply *1* to agree and finish, or *2* for not now."
        if User.objects.filter(phone=phone).exists():
            _go(s, "menu")
            return "This number already has a Landed account. Reply *menu* to see your options."
        try:
            with transaction.atomic():
                b = Business.objects.create(name=d["business"], phone=phone, alert_phone=phone)
                user = User.objects.create_user(phone, None, name=d["name"], business=b, role=User.Role.OWNER)
                set_payout_account(b, bank_code=d["bank_code"], account_number=d["account"])
        except InvoiceError as e:
            _go(s, "ob_bank", **{k: d[k] for k in ("business", "name")})
            return f"That didn't work: {e}\n\n" + _bank_menu()
        _go(s, "menu")
        from .bot import MENU

        return (f"✅ *You're in, {b.name}!*\nMoney goes to {d['bank_name']} ••{d['account'][-4:]}. "
                "Every payment is confirmed by the bank.\n\n" + MENU + "\n\nReply *web* any time for a link to your dashboard.")

    _go(s, "menu")
    return None
