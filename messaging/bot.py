"""Seller bot on WhatsApp: a numbered menu, like MTN's *131# codes.

Sellers reply with a number (or a letter: a=1, b=2 ...). "menu", "hi" or 0 always goes back to the main menu.
Typed shortcuts also work: "invoice Tunde 45000 for rice", "sold 2 bags rice 90k cash", "spent 5k fuel",
"today", "week", "owe", "undo". Pro businesses also get the AI assistant (assistant.handle), which uses the
same services as this menu.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from django.db.models import F, Max, Sum
from django.utils import timezone

from accounts.models import normalize_phone
from payments.models import Customer, Invoice, Payment
from payments.money import naira, naira_to_kobo
from payments.services.invoicing import InvoiceError, cancel_invoice, create_invoice, find_or_create_customer
from records import services as rec
from records.models import Expense, Product, Sale

from .models import BotSession
from .parse import parse_amount, parse_entry

SESSION_MINUTES = 10
PHONE = r"(?:\+?234|0)[789][01]\d{8}"
INVOICE_RE = re.compile(
    rf"^\s*(?:invoice|inv)\s+(?P<name>.+?)\s+(?:(?P<phone>{PHONE})\s+)?(?P<amount>₦?\d[\d,]*(?:\.\d+)?\s*[km]?)\b"
    rf"\s*(?:for\s+(?P<desc>.+))?\s*$", re.IGNORECASE)

MENU = ("*Landed* 👋 Reply with a number:\n\n"
        "1. New invoice\n"
        "2. Record a sale\n"
        "3. Record an expense\n"
        "4. Summary\n"
        "5. Who owes me\n"
        "6. Customers\n"
        "7. Products & stock\n"
        "8. Payments\n"
        "9. Settings\n\n"
        "Reply *menu* or *0* any time to come back here.")
BACK = "\n\n0. Main menu"
CHANNEL_MENU = "How did they pay?\n1. Cash\n2. POS\n3. Bank transfer\n4. On credit (they'll pay later)"
CHANNEL_BY_NUM = {1: Sale.Channel.CASH, 2: Sale.Channel.POS, 3: Sale.Channel.TRANSFER, 4: Sale.Channel.CREDIT}
PERIODS = {1: "today", 2: "yesterday", 3: "week", 4: "month", 5: "last month"}


@dataclass
class Parsed:
    name: str
    amount: int
    description: str
    phone: str | None


def parse_invoice(text: str) -> Parsed | None:
    m = INVOICE_RE.match(text.strip())
    if not m:
        return None
    try:
        amount = naira_to_kobo(m.group("amount"))
    except ValueError:
        return None
    return Parsed(m.group("name").strip().title(), amount, (m.group("desc") or "").strip(), m.group("phone"))


def choice(text: str) -> int | None:
    """'2', ' 2. ', 'b', 'B' -> 2. Anything else -> None."""
    t = text.strip().lower().rstrip(".)")
    if t.isdigit():
        return int(t)
    if len(t) == 1 and "a" <= t <= "i":
        return ord(t) - ord("a") + 1
    return None


# ---------- session ----------

def _session(phone: str) -> BotSession:
    s, _ = BotSession.objects.get_or_create(phone=phone)
    if timezone.now() - s.updated_at > timedelta(minutes=SESSION_MINUTES):
        s.state, s.data = "menu", {}
    return s


def in_flow(phone: str) -> bool:
    """True while someone is part-way through a menu flow (the AI leaves those to the menu)."""
    s = BotSession.objects.filter(phone=phone).first()
    return bool(s and s.state != "menu" and timezone.now() - s.updated_at <= timedelta(minutes=SESSION_MINUTES))


def _go(s: BotSession, state: str, **data) -> None:
    s.state, s.data, s.updated_at = state, data, timezone.now()
    s.save()


def _reset(s: BotSession) -> str:
    _go(s, "menu")
    return MENU


def _numbered(items) -> str:
    return "\n".join(f"{n}. {t}" for n, t in enumerate(items, 1))


# ---------- shared screens ----------

def _today(b, show_profit=True) -> str:
    text = rec.summary_text(b, "today", show_profit=show_profit)
    unmatched = Payment.objects.filter(business=b, status=Payment.Status.UNMATCHED).count()
    if unmatched:
        text += f"\n⚠️ {unmatched} payment{'s' if unmatched != 1 else ''} to assign (reply 8, then 2)"
    return text


def _invoice_line(i: Invoice) -> str:
    who = i.customer.name if i.customer else "No name"
    return f"{who}, {i.ref}: {naira(i.balance)}" + (" (part-paid)" if i.status == Invoice.Status.PART_PAID else "")


def _recent_customers(b, n=6) -> list[Customer]:
    return list(Customer.objects.filter(business=b).annotate(last=Max("invoices__created_at"))
                .order_by(F("last").desc(nulls_last=True), "-created_at")[:n])


def _products(b, n=8) -> list[Product]:
    return list(Product.objects.filter(business=b, active=True)
                .annotate(sold=Sum("sales__quantity")).order_by(F("sold").desc(nulls_last=True), "name")[:n])


def _product_line(p: Product) -> str:
    bits = [p.name]
    if p.price:
        bits.append(naira(p.price) + (f"/{p.unit}" if p.unit else ""))
    if p.tracks_stock:
        bits.append(f"{p.stock} left" + (" ⚠️" if p.low else ""))
    return " · ".join(bits)


def _created_reply(inv: Invoice, customer: Customer) -> str:
    from .notify import pay_url

    b = inv.business
    head = f"✅ {inv.ref} created for {customer.name}: {naira(inv.amount)}"
    if inv.amount_paid:
        head += f" ({naira(inv.amount_paid)} covered by their credit)"
    if inv.status == Invoice.Status.PAID:
        return head + "\nFully covered by their credit. Nothing to pay." + BACK
    if customer.phone:
        return head + f"\n\nSent to {customer.name} on WhatsApp. I'll tell you the moment they pay." + BACK
    return (head + "\n\nForward this to your customer 👇\n\n"
            f"Hello {customer.first_name}, here is your invoice from {b.name}: {inv.ref}, {naira(inv.balance)}"
            + (f" for {inv.description}" if inv.description else "")
            + f".\n\nPay by bank transfer here: {pay_url(inv)}\nYour payment is confirmed automatically." + BACK)


def _sale_reply(r: rec.SaleResult) -> str:
    s = r.sale
    how = dict(Sale.Channel.choices)[s.channel].split(" (")[0].lower()
    msg = f"✅ Recorded: {s.label}, {naira(s.amount)} ({how})"
    if s.customer and s.channel != Sale.Channel.CREDIT:
        msg += f" to {s.customer.name}"
    if r.invoice:
        msg += f"\n{s.customer.name} now owes you {naira(r.invoice.balance)} ({r.invoice.ref})."
    if s.product and s.product.tracks_stock:
        p = Product.objects.get(pk=s.product_id)
        msg += f"\n{p.name} left: {p.stock}"
    if r.low_stock:
        msg += f"\n⚠️ {r.low_stock.name} is running low."
    return msg + "\nReply *undo* to remove it." + BACK


def _owner_only(user) -> str | None:
    return None if user.is_owner else "Only the business owner can do that." + BACK


# ---------- main entry ----------

def handle(user, text: str) -> str:
    b = user.business
    raw = text.strip()
    low = raw.lower()
    s = _session(user.phone)

    # always-available words
    if low in {"menu", "hi", "hello", "start", "help", "0", "#", "*", "home"}:
        return _reset(s)
    if low in {"web", "login", "log in", "dashboard", "link"}:
        from accounts.links import login_link

        return ("Here's your one-tap login link for the Landed dashboard. It works once and expires in 15 minutes. "
                "Don't share it.\n\n" + login_link(user) + BACK)
    if low in {"delete my account", "delete account"}:
        import logging

        logging.getLogger("landed.privacy").warning("DELETE_REQUEST business=%s user=%s", b.pk if b else None, user.pk)
        return ("We've received your request to delete your Landed account. Someone from Landed will confirm on "
                "WhatsApp, then your profile, customers and messages are deleted within 30 days. Money already "
                "received is still paid out to you." + BACK)
    if low in {"fees", "fee", "fees me", "fees customer", "fees customers"}:
        return _fees(user, low)
    if low in {"undo", "undo last", "undo that"}:
        _go(s, "menu")
        try:
            return "↩️ " + rec.undo_last(b, user) + BACK
        except rec.RecordError as e:
            return str(e) + BACK
    if low in {"today", "yesterday", "week", "this week", "month", "this month", "last month", "summary", "report"}:
        _go(s, "menu")
        period = "today" if low in {"summary", "report"} else low
        return rec.summary_text(b, period, show_profit=user.is_owner) + BACK
    if low in {"unpaid", "owe", "owing", "debtors", "who owes me"}:
        return _screen_debtors(s, b)
    if low in {"stock", "products"}:
        return _screen_products(s, b)
    if low.startswith(("invoice ", "inv ")):
        return _quick_invoice(s, user, raw)
    if low.startswith(("sold ", "sale ")):
        return _quick_sale(s, user, raw.split(" ", 1)[1])
    if low.startswith(("spent ", "expense ")):
        return _quick_expense(s, user, raw.split(" ", 1)[1])

    c = choice(raw)
    st = s.state

    if st == "menu":
        if c == 1:
            return _start_invoice(s, b)
        if c == 2:
            return _start_sale(s, b)
        if c == 3:
            _go(s, "exp")
            return ("*Record an expense*\nType the amount and what it was for, e.g. *5k fuel* or *2500 transport*."
                    + BACK)
        if c == 4:
            _go(s, "summary")
            return "*Summary*\n" + _numbered(["Today", "Yesterday", "This week", "This month", "Last month"]) + BACK
        if c == 5:
            return _screen_debtors(s, b)
        if c == 6:
            return _screen_customers(s, b)
        if c == 7:
            return _screen_products(s, b)
        if c == 8:
            _go(s, "payments")
            n = Payment.objects.filter(business=b, status=Payment.Status.UNMATCHED).count()
            return ("*Payments*\n1. Recent payments\n2. Payments to assign" + (f" ({n})" if n else "")
                    + "\n3. Money on its way to my bank" + BACK)
        if c == 9:
            return _screen_settings(s, user)
        return "Please reply with a number from the menu.\n\n" + MENU

    # ---- new invoice: who -> amount -> what for -> (phone) -> confirm
    if st == "inv_who":
        ids = s.data.get("ids", [])
        if c is not None and 1 <= c <= len(ids):
            cust = Customer.objects.filter(pk=ids[c - 1], business=b).first()
            if not cust:
                return _reset(s)
            _go(s, "inv_amount", customer_id=cust.pk, name=cust.name)
        elif c is not None:
            return "Reply with a number from the list, or type the customer's name."
        else:
            name = " ".join(raw.split()).title()[:120]
            if len(name) < 2:
                return "Type the customer's name, e.g. *Tunde Bello*."
            _go(s, "inv_amount", name=name)
        return f"How much is {s.data['name']}'s invoice?\nType the amount, e.g. *45000* or *45k*" + BACK

    if st == "inv_amount":
        amount = parse_amount(raw) or 0
        if amount < 10000:
            return "Type the amount in naira, e.g. *45000* or *45k* (at least ₦100)."
        _go(s, "inv_desc", **{**s.data, "amount": amount})
        return "What is it for?\nE.g. *3 bags of rice*\n\nOr reply *1* to skip."

    if st == "inv_desc":
        desc = "" if c == 1 else raw[:300]
        data = {**s.data, "desc": desc}
        cust = Customer.objects.filter(pk=data.get("customer_id"), business=b).first() if data.get("customer_id") else None
        if not cust:
            cust = find_or_create_customer(b, data["name"])
            data["customer_id"] = cust.pk
        if not cust.phone:
            _go(s, "inv_phone", **data)
            return (f"What's {cust.first_name}'s WhatsApp number? I'll send the invoice to them.\n\n"
                    "Or reply *1* to skip (you'll get a message to forward).")
        _go(s, "inv_confirm", **data)
        return _confirm_text(cust, data)

    if st == "inv_phone":
        data = dict(s.data)
        cust = Customer.objects.filter(pk=data["customer_id"], business=b).first()
        if not cust:
            return _reset(s)
        if c != 1:
            phone = normalize_phone(raw)
            if len(phone) < 12:
                return "That doesn't look like a phone number. Type it like *0803 123 4567*, or reply *1* to skip."
            cust.phone = phone
            cust.save(update_fields=["phone"])
        _go(s, "inv_confirm", **data)
        return _confirm_text(cust, data)

    if st == "inv_confirm":
        if c not in (1, 2):
            return "Reply *1* to create and send, *2* to create only, or *0* to cancel."
        data = s.data
        cust = Customer.objects.filter(pk=data["customer_id"], business=b).first()
        try:
            inv = create_invoice(b, amount=data["amount"], customer=cust, description=data.get("desc", ""),
                                 created_by=user, send=(c == 1 and bool(cust and cust.phone)))
        except InvoiceError as e:
            _go(s, "menu")
            return f"Couldn't create the invoice: {e}" + BACK
        _go(s, "menu")
        if c == 2 and cust:
            phone, cust.phone = cust.phone, ""  # show the forwardable text instead
            reply = _created_reply(inv, cust)
            cust.phone = phone
            return reply
        return _created_reply(inv, cust)

    # ---- record a sale: what -> (amount) -> how paid -> (who, if credit)
    if st == "sale_what":
        ids = s.data.get("ids", [])
        if c is not None and 1 <= c <= len(ids):
            p = Product.objects.filter(pk=ids[c - 1], business=b).first()
            if not p:
                return _reset(s)
            _go(s, "sale_qty", product_id=p.pk)
            return f"How many {p.unit or p.name} did you sell?\nType a number, e.g. *2*" + BACK
        if c is not None:
            return "Reply with a number from the list, or type what you sold and the amount, e.g. *2 bags rice 90k*."
        e = parse_entry(raw)
        p = rec.find_product(b, e.item) if e.item else None
        data = {"qty": e.quantity, "item": e.item[:200], "product_id": p.pk if p else None}
        if e.amount is None and p and p.price:
            data["amount"] = p.price * e.quantity
        elif e.amount is not None:
            data["amount"] = e.amount
        if "amount" not in data:
            _go(s, "sale_amount", **data)
            return f"How much was it in total?\nE.g. *45000* or *45k*" + BACK
        if e.channel:
            return _finish_sale(s, user, {**data, "channel": e.channel})
        _go(s, "sale_how", **data)
        return f"{naira(data['amount'])} for {e.item or (p.name if p else 'this sale')}.\n\n" + CHANNEL_MENU + BACK

    if st == "sale_qty":
        if c is None or c < 1:
            return "Type how many, e.g. *2*."
        p = Product.objects.filter(pk=s.data.get("product_id"), business=b).first()
        if not p:
            return _reset(s)
        data = {**s.data, "qty": c}
        if p.price:
            data["amount"] = p.price * c
            _go(s, "sale_how", **data)
            return (f"{c} × {p.name} = {naira(data['amount'])}\n(Type a different amount if it wasn't that.)\n\n"
                    + CHANNEL_MENU + BACK)
        _go(s, "sale_amount", **data)
        return "How much was it in total?\nE.g. *45000* or *45k*" + BACK

    if st == "sale_amount":
        amount = parse_amount(raw)
        if not amount:
            return "Type the amount, e.g. *45000* or *45k*."
        _go(s, "sale_how", **{**s.data, "amount": amount})
        return CHANNEL_MENU + BACK

    if st == "sale_how":
        if c in CHANNEL_BY_NUM:
            return _finish_sale(s, user, {**s.data, "channel": CHANNEL_BY_NUM[c]})
        amount = parse_amount(raw)
        if amount:  # a corrected total
            _go(s, "sale_how", **{**s.data, "amount": amount})
            return f"Got it, {naira(amount)}.\n\n" + CHANNEL_MENU + BACK
        return "Reply 1, 2, 3 or 4."

    if st == "sale_who":
        ids = s.data.get("ids", [])
        if c is not None and 1 <= c <= len(ids):
            cust = Customer.objects.filter(pk=ids[c - 1], business=b).first()
        else:
            name = " ".join(raw.split()).title()[:120]
            if len(name) < 2:
                return "Type the customer's name."
            cust = find_or_create_customer(b, name)
        return _finish_sale(s, user, {**s.data, "customer_id": cust.pk})

    # ---- expense
    if st == "exp":
        return _quick_expense(s, user, raw)

    # ---- summary
    if st == "summary":
        if c not in PERIODS:
            return "Reply 1 to 5." + BACK
        _go(s, "menu")
        return rec.summary_text(b, PERIODS[c], show_profit=user.is_owner) + BACK

    # ---- who owes me -> one customer -> remind / record payment / invoices
    if st == "debtors":
        ids = s.data.get("ids", [])
        if c is None or not 1 <= c <= len(ids):
            return "Reply with a number from the list." + BACK
        cust = Customer.objects.filter(pk=ids[c - 1], business=b).first()
        return _screen_debtor(s, b, cust) if cust else _reset(s)

    if st == "debtor":
        cust = Customer.objects.filter(pk=s.data.get("id"), business=b).first()
        if not cust:
            return _reset(s)
        if c == 1:
            n = _remind_customer(b, cust)
            _go(s, "menu")
            if not n:
                return f"{cust.name} has no WhatsApp number saved, so I can't remind them. Add it under 6. Customers." + BACK
            return f"Reminder sent to {cust.name} ✅" + BACK
        if c == 2:
            _go(s, "debt_pay", id=cust.pk)
            return (f"How much did {cust.first_name} pay, and how? E.g. *20k cash*, *15000 pos* or *10k transfer*.\n"
                    "(Money paid through the Landed link is recorded automatically.)" + BACK)
        if c == 3:
            invs = list(cust.invoices.filter(status__in=Invoice.OPEN).order_by("created_at")[:9])
            if not invs:
                return "No open invoices." + BACK
            _go(s, "invoices", ids=[i.pk for i in invs])
            return "Reply with a number:\n\n" + _numbered(_invoice_line(i) for i in invs) + BACK
        return "Reply 1, 2 or 3." + BACK

    if st == "debt_pay":
        cust = Customer.objects.filter(pk=s.data.get("id"), business=b).first()
        e = parse_entry(raw)
        if not cust or not e.amount:
            return "Type the amount and how they paid, e.g. *20k cash*."
        try:
            paid = rec.record_debt_payment(b, cust, e.amount, channel=e.channel if e.channel in Sale.MONEY_IN else "cash",
                                           user=user)
        except rec.RecordError as err:
            return str(err) + BACK
        _go(s, "menu")
        left = sum(i.balance for i in cust.invoices.filter(status__in=Invoice.OPEN))
        return (f"✅ Recorded {naira(e.amount)} from {cust.name}" + (f" against {', '.join(i.ref for i in paid)}" if paid else "")
                + f".\nThey now owe {naira(left)}." + BACK)

    # ---- one invoice -> remind / link / resend / cancel
    if st == "invoices":
        ids = s.data.get("ids", [])
        if c is None or not 1 <= c <= len(ids):
            return "Reply with a number from the list." + BACK
        inv = Invoice.objects.filter(pk=ids[c - 1], business=b).select_related("customer").first()
        if not inv or not inv.is_open:
            return "That invoice is already settled." + BACK
        _go(s, "invoice", id=inv.pk)
        return (f"*{inv.ref}* · {inv.customer.name if inv.customer else 'No name'}\n"
                f"{inv.description or 'No description'}\n{naira(inv.amount_paid)} paid · {naira(inv.balance)} left\n\n"
                "1. Send a reminder\n2. Get the pay link\n3. Send the invoice again\n4. Cancel this invoice" + BACK)

    if st == "invoice":
        from . import notify

        inv = Invoice.objects.filter(pk=s.data.get("id"), business=b).select_related("customer").first()
        if not inv:
            return _reset(s)
        has_phone = bool(inv.customer and inv.customer.phone)
        if c == 1:
            if not has_phone:
                return "This customer has no WhatsApp number saved. Reply 2 for the pay link to forward." + BACK
            notify.queue(b, inv.customer.phone, "landed_reminder",
                         [inv.customer.first_name, b.name, naira(inv.balance), inv.ref, notify.pay_url(inv)], inv)
            _go(s, "menu")
            return f"Reminder sent to {inv.customer.name} ✅" + BACK
        if c == 2:
            _go(s, "menu")
            return f"Pay link for {inv.ref}:\n{notify.pay_url(inv)}\n\nForward it to your customer." + BACK
        if c == 3:
            if not has_phone:
                return "This customer has no WhatsApp number saved. Reply 2 for the pay link to forward." + BACK
            notify.invoice_sent(inv)
            _go(s, "menu")
            return f"{inv.ref} sent to {inv.customer.name} again ✅" + BACK
        if c == 4:
            stop = _owner_only(user)
            if stop:
                return stop
            _go(s, "invoice_cancel", id=inv.pk)
            return f"Cancel {inv.ref} ({naira(inv.amount)})? The customer won't be able to pay it.\n1. Yes, cancel it\n2. No" + BACK
        return "Reply 1, 2, 3 or 4." + BACK

    if st == "invoice_cancel":
        inv = Invoice.objects.filter(pk=s.data.get("id"), business=b).first()
        _go(s, "menu")
        if c != 1 or not inv:
            return "Okay, nothing changed." + BACK
        try:
            cancel_invoice(inv)
        except InvoiceError as e:
            return str(e) + BACK
        return f"{inv.ref} cancelled." + BACK

    # ---- customers
    if st == "customers":
        ids = s.data.get("ids", [])
        if low in {"new", "add", "+"}:
            _go(s, "cust_new")
            return "Type the new customer's name and WhatsApp number, e.g. *Ada Obi 08031234567*" + BACK
        if c is not None and 1 <= c <= len(ids):
            cust = Customer.objects.filter(pk=ids[c - 1], business=b).first()
        elif c is None:
            cust = rec.find_customer(b, raw)
        else:
            cust = None
        if not cust:
            return "I couldn't find that customer. Type part of their name, *new* to add one, or *0* for the menu."
        return _screen_customer(s, b, cust)

    if st == "cust_new":
        m = re.search(PHONE, raw.replace(" ", ""))
        phone = m.group(0) if m else None
        name = re.sub(r"[\d+\s]{7,}", " ", raw).strip()
        if len(name) < 2:
            return "Type the name, then the number, e.g. *Ada Obi 08031234567*."
        cust = find_or_create_customer(b, name.title(), phone)
        _go(s, "menu")
        return f"✅ Saved {cust.name}" + (f" ({cust.phone})" if cust.phone else "") + BACK

    if st == "customer":
        cust = Customer.objects.filter(pk=s.data.get("id"), business=b).first()
        if not cust:
            return _reset(s)
        if c == 1:
            stop = _needs_payout(b)
            if stop:
                return stop
            _go(s, "inv_amount", customer_id=cust.pk, name=cust.name)
            return f"How much is {cust.name}'s invoice?\nType the amount, e.g. *45000* or *45k*" + BACK
        if c == 2:
            _go(s, "debt_pay", id=cust.pk)
            return f"How much did {cust.first_name} pay, and how? E.g. *20k cash*." + BACK
        if c == 3:
            _go(s, "cust_phone", id=cust.pk)
            return f"Type {cust.first_name}'s WhatsApp number." + BACK
        return "Reply 1, 2 or 3." + BACK

    if st == "cust_phone":
        cust = Customer.objects.filter(pk=s.data.get("id"), business=b).first()
        phone = normalize_phone(raw)
        if not cust or len(phone) < 12:
            return "Type the number like *0803 123 4567*."
        cust.phone = phone
        cust.save(update_fields=["phone"])
        _go(s, "menu")
        return f"✅ {cust.name}'s number saved." + BACK

    # ---- products & stock
    if st == "products":
        ids = s.data.get("ids", [])
        if low in {"new", "add", "+"} or (c is None and parse_entry(raw).amount):
            if c is None and low not in {"new", "add", "+"}:
                return _add_product(s, b, raw)
            _go(s, "prod_new")
            return ("Type the product name and price, e.g. *Rice 45000* or *Jollof tray 35k*.\n"
                    "Add how many you have to track stock: *Rice 45000 20*" + BACK)
        if c is not None and 1 <= c <= len(ids):
            p = Product.objects.filter(pk=ids[c - 1], business=b).first()
        elif c is None:
            p = rec.find_product(b, raw)
        else:
            p = None
        if not p:
            return "Reply with a number, type a product name, or *new* to add one." + BACK
        _go(s, "product", id=p.pk)
        return (f"*{_product_line(p)}*\n\n1. Add new stock\n2. Set the stock count\n3. Change the price\n"
                "4. Remove this product" + BACK)

    if st == "prod_new":
        return _add_product(s, b, raw)

    if st == "product":
        p = Product.objects.filter(pk=s.data.get("id"), business=b).first()
        if not p:
            return _reset(s)
        prompts = {1: ("prod_add", f"How many {p.unit or p.name} came in?"),
                   2: ("prod_set", f"How many {p.unit or p.name} do you have now?"),
                   3: ("prod_price", f"What's the new price for {p.name}?")}
        if c in prompts:
            if c == 3:
                stop = _owner_only(user)
                if stop:
                    return stop
            state, q = prompts[c]
            _go(s, state, id=p.pk)
            return q + BACK
        if c == 4:
            stop = _owner_only(user)
            if stop:
                return stop
            p.active = False
            p.save(update_fields=["active"])
            _go(s, "menu")
            return f"{p.name} removed from your products." + BACK
        return "Reply 1, 2, 3 or 4." + BACK

    if st in ("prod_add", "prod_set"):
        p = Product.objects.filter(pk=s.data.get("id"), business=b).first()
        if not p or c is None:
            return "Type a number, e.g. *20*."
        p = rec.add_stock(p, c) if st == "prod_add" else rec.set_stock(p, c)
        _go(s, "menu")
        return f"✅ {p.name}: {p.stock} in stock." + BACK

    if st == "prod_price":
        p = Product.objects.filter(pk=s.data.get("id"), business=b).first()
        amount = parse_amount(raw)
        if not p or not amount:
            return "Type the price, e.g. *48000* or *48k*."
        old = p.price
        p.price = amount
        p.save(update_fields=["price"])
        _go(s, "menu")
        return f"✅ {p.name}: {naira(old) + ' → ' if old else ''}{naira(amount)}" + BACK

    # ---- payments
    if st == "payments":
        if c == 1:
            _go(s, "menu")
            pays = Payment.objects.filter(business=b).select_related("invoice", "customer")[:6]
            if not pays:
                return "No payments yet." + BACK
            return "*Recent payments*\n" + "\n".join(
                f"• {timezone.localtime(p.paid_at):%d %b %H:%M} {p.customer.name if p.customer else p.payer_name}: "
                f"{naira(p.amount)}" + (f" ({p.invoice.ref})" if p.invoice else "") for p in pays) + BACK
        if c == 2:
            pays = list(Payment.objects.filter(business=b, status=Payment.Status.UNMATCHED).order_by("-paid_at")[:9])
            if not pays:
                _go(s, "menu")
                return "Nothing to assign. Every payment is matched ✅" + BACK
            _go(s, "unmatched", ids=[p.pk for p in pays])
            return ("*Payments to assign*\nReply with a number:\n\n"
                    + _numbered(f"{naira(p.amount)} from {p.payer_name or 'unknown'}, "
                                f"{timezone.localtime(p.paid_at):%d %b}" for p in pays) + BACK)
        if c == 3:
            _go(s, "menu")
            return _payouts_text(b) + BACK
        return "Reply 1, 2 or 3." + BACK

    if st == "unmatched":
        ids = s.data.get("ids", [])
        if c is None or not 1 <= c <= len(ids):
            return "Reply with a number from the list." + BACK
        pay = Payment.objects.filter(pk=ids[c - 1], business=b, status=Payment.Status.UNMATCHED).first()
        if not pay:
            return _reset(s)
        invs = list(Invoice.objects.filter(business=b, status__in=Invoice.OPEN).select_related("customer")
                    .order_by("-created_at")[:8])
        _go(s, "assign", id=pay.pk, inv_ids=[i.pk for i in invs])
        opts = _numbered([_invoice_line(i) for i in invs] + ["Mark as refunded (you sent it back)"])
        return f"{naira(pay.amount)} from {pay.payer_name or 'unknown'}. Which invoice is it for?\n\n{opts}" + BACK

    if st == "assign":
        from payments.services import matching

        pay = Payment.objects.filter(pk=s.data.get("id"), business=b, status=Payment.Status.UNMATCHED).first()
        inv_ids = s.data.get("inv_ids", [])
        if not pay:
            return _reset(s)
        if c == len(inv_ids) + 1:
            stop = _owner_only(user)
            if stop:
                return stop
            _go(s, "refund_confirm", id=pay.pk)
            return (f"Mark {naira(pay.amount)} from {pay.payer_name or 'unknown'} as refunded? Only do this after you "
                    "have sent the money back yourself.\n1. Yes\n2. No" + BACK)
        if c is None or not 1 <= c <= len(inv_ids):
            return "Reply with a number from the list." + BACK
        inv = Invoice.objects.filter(pk=inv_ids[c - 1], business=b).first()
        try:
            matching.assign(pay, b, invoice=inv, actor=user)
        except matching.ActionError as e:
            return str(e) + BACK
        _go(s, "menu")
        return f"✅ {naira(pay.amount)} assigned to {inv.ref}." + BACK

    if st == "refund_confirm":
        from payments.services import matching

        pay = Payment.objects.filter(pk=s.data.get("id"), business=b).first()
        _go(s, "menu")
        if c != 1 or not pay:
            return "Okay, nothing changed." + BACK
        try:
            matching.refund_unmatched(pay, b, actor=user)
        except matching.ActionError as e:
            return str(e) + BACK
        return "Marked as refunded." + BACK

    # ---- settings
    if st == "settings":
        stop = _owner_only(user)
        if stop:
            return stop
        if c == 1:
            _go(s, "menu")
            return _fees(user, "fees")
        if c == 2:
            _go(s, "set_reminders")
            return (f"Reminders now go out {b.reminder_days or 'never'} day(s) after an invoice is sent.\n"
                    "Type new days separated by commas, e.g. *2,5,10*, or *none* to stop reminders." + BACK)
        if c == 3:
            _go(s, "set_due")
            return f"Invoices are due {b.due_days} days after they're sent. Type the new number of days." + BACK
        if c == 4:
            b.daily_summary = not b.daily_summary
            b.save(update_fields=["daily_summary"])
            _go(s, "menu")
            return ("✅ Evening summary is on. You'll get one each evening you have activity." if b.daily_summary
                    else "✅ Evening summary is off.") + BACK
        if c == 5:
            return _screen_staff(s, b)
        if c == 6:
            _go(s, "menu")
            from .notify import dashboard_url

            return ("For your safety, the bank account you're paid into can only be changed on the web:\n"
                    + dashboard_url("payout_setup") + "\nReply *web* for a one-tap login link." + BACK)
        return "Reply 1 to 6." + BACK

    if st == "set_reminders":
        if low in {"none", "no", "off", "stop"}:
            b.reminder_days = ""
        else:
            days = [d.strip() for d in raw.split(",") if d.strip()]
            if not days or not all(d.isdigit() and 0 < int(d) <= 90 for d in days):
                return "Type whole days separated by commas, e.g. *2,5,10*."
            b.reminder_days = ",".join(str(int(d)) for d in sorted(set(days), key=int))
        b.save(update_fields=["reminder_days"])
        _go(s, "menu")
        return f"✅ Reminders: {b.reminder_days or 'off'}." + BACK

    if st == "set_due":
        if c is None or not 0 <= c <= 365:
            return "Type a number of days, e.g. *7*."
        b.due_days = c
        b.save(update_fields=["due_days"])
        _go(s, "menu")
        return f"✅ New invoices are due after {c} days." + BACK

    if st == "staff":
        ids = s.data.get("ids", [])
        if c == 1:
            _go(s, "staff_add")
            return "Type the staff member's name and WhatsApp number, e.g. *Emeka Obi 08031234567*" + BACK
        if c is not None and 2 <= c <= len(ids) + 1:
            from accounts.models import User

            u = User.objects.filter(pk=ids[c - 2], business=b).first()
            if not u:
                return _reset(s)
            _go(s, "staff_remove", id=u.pk)
            return f"Remove {u.name}'s access to Landed?\n1. Yes, remove\n2. No" + BACK
        return "Reply with a number." + BACK

    if st == "staff_add":
        from accounts.services import StaffError, add_staff

        m = re.search(PHONE, raw.replace(" ", ""))
        name = re.sub(r"[\d+\s]{7,}", " ", raw).strip()
        if not m:
            return "Add their number too, e.g. *Emeka Obi 08031234567*."
        try:
            u = add_staff(b, name, m.group(0))
        except StaffError as e:
            return str(e) + BACK
        _go(s, "menu")
        return (f"✅ {u.name} can now use Landed. They just send *Hi* to this number from their WhatsApp. "
                "They can record sales and payments, but can't see profit or change settings." + BACK)

    if st == "staff_remove":
        from accounts.models import User
        from accounts.services import StaffError, remove_staff

        u = User.objects.filter(pk=s.data.get("id"), business=b).first()
        _go(s, "menu")
        if c != 1 or not u:
            return "Okay, nothing changed." + BACK
        try:
            remove_staff(b, u)
        except StaffError as e:
            return str(e) + BACK
        return f"{u.name} removed." + BACK

    return _reset(s)


# ---------- flows ----------

def _fees(user, low: str) -> str:
    b = user.business
    customer = b.FeesPaidBy.CUSTOMER
    if low in {"fees me", "fees customer", "fees customers"}:
        if not user.is_owner:
            return "Only the business owner can change who pays the fees." + BACK
        b.fees_paid_by = customer if low.startswith("fees customer") else b.FeesPaidBy.SELLER
        b.save(update_fields=["fees_paid_by"])
        head = "✅ Saved. "
    else:
        head = ""
    if b.fees_paid_by == customer:
        now = ("Your *customers pay the fees*. They see the fee before paying, and you receive the full invoice amount.\n\n"
               "Reply *fees me* to pay the fees yourself instead.")
    else:
        now = ("*You pay the fees* (Paystack's charge plus Landed's 1%). Customers send the invoice amount, and the fees "
               "come off before it reaches your bank.\n\nReply *fees customer* to have customers pay the fees instead.")
    return head + now + BACK


def _payouts_text(b) -> str:
    from payments.services.payouts import summary

    from .notify import dashboard_url, short_bank

    sm = summary(b)
    bank = short_bank(b.payout_bank_name) if b.payout_bank_name else "your bank"
    if not sm["on_way"]:
        msg = f"Nothing waiting. Everything has been sent to {bank} ✅"
    elif sm["late"]:
        msg = (f"*{naira(sm['on_way'])}* is on its way to {bank} but taking longer than usual. "
               "Your money is safe and confirmed; we'll message you the moment Paystack sends it.")
    else:
        msg = (f"*{naira(sm['on_way'])}* from {sm['on_way_n']} payment{'s' if sm['on_way_n'] != 1 else ''} "
               f"is on its way to {bank}, expected by {sm['expected']:%a %d %b}.")
    if sm["sent_month"]:
        msg += f"\nSent to {bank} this month: {naira(sm['sent_month'])}"
    msg += "\n(Paystack pays out once you have more than ₦100 waiting.)"
    return msg + f"\nDetails: {dashboard_url('payouts')}"


def _needs_payout(b) -> str | None:
    if b.can_receive_payments:
        return None
    from .notify import dashboard_url

    return ("Before you send invoices, add the bank account you want to be paid into. It takes a minute:\n"
            + dashboard_url("payout_setup") + BACK)


def _start_invoice(s, b) -> str:
    stop = _needs_payout(b)
    if stop:
        return stop
    recent = _recent_customers(b, 5)
    _go(s, "inv_who", ids=[c.pk for c in recent])
    if not recent:
        return "*New invoice*\nWho is it for? Type the customer's name." + BACK
    return ("*New invoice*\nWho is it for? Reply with a number, or type a new name:\n\n"
            + _numbered(c.name for c in recent) + BACK)


def _start_sale(s, b) -> str:
    prods = _products(b)
    _go(s, "sale_what", ids=[p.pk for p in prods])
    head = "*Record a sale*\nType what you sold and the amount, e.g. *2 bags rice 90k cash*"
    if prods:
        head += "\n\nOr pick a product:\n" + _numbered(_product_line(p) for p in prods)
    return head + BACK


def _finish_sale(s, user, data: dict) -> str:
    b = user.business
    if data["channel"] == Sale.Channel.CREDIT and not data.get("customer_id"):
        recent = _recent_customers(b, 5)
        _go(s, "sale_who", **data, ids=[c.pk for c in recent])
        return ("Who bought on credit? Reply with a number or type their name:\n\n"
                + _numbered(c.name for c in recent) if recent else "Who bought on credit? Type their name.") + BACK
    p = Product.objects.filter(pk=data.get("product_id"), business=b).first() if data.get("product_id") else None
    cust = Customer.objects.filter(pk=data.get("customer_id"), business=b).first() if data.get("customer_id") else None
    desc = "" if p and (data.get("item") or "").lower() in ("", p.name.lower()) else data.get("item", "")
    try:
        r = rec.record_sale(b, data.get("amount"), product=p, quantity=data.get("qty", 1), channel=data["channel"],
                            customer=cust, description=desc, user=user)
    except rec.RecordError as e:
        return str(e) + BACK
    _go(s, "menu")
    return _sale_reply(r)


def _quick_sale(s, user, text: str) -> str:
    _go(s, "sale_what", ids=[])
    return handle(user, text)


def _quick_expense(s, user, text: str) -> str:
    e = parse_entry(text)
    if not e.amount:
        _go(s, "exp")
        return "Type the amount and what it was for, e.g. *5k fuel*." + BACK
    x = rec.record_expense(user.business, e.amount, note=e.item, user=user)
    _go(s, "menu")
    return (f"✅ Expense recorded: {naira(x.amount)}, {x.get_category_display().lower()}"
            + (f" ({x.note})" if x.note else "") + "\nReply *undo* to remove it." + BACK)


def _add_product(s, b, raw: str) -> str:
    e = parse_entry(raw)
    nums = [int(t) for t in raw.replace(",", "").split() if t.isdigit()]
    stock = None
    if e.amount and len(nums) >= 2 and nums[-1] * 100 != e.amount:
        stock = nums[-1]
    name = " ".join(t for t in e.item.split() if not (stock is not None and t == str(stock))).strip()
    if len(name) < 2 or not e.amount:
        return "Type the name and price, e.g. *Rice 45000* (add a number at the end to track stock)."
    p = rec.add_product(b, name.title(), e.amount, stock=stock)
    _go(s, "menu")
    return f"✅ Saved: {_product_line(p)}" + BACK


def _confirm_text(cust: Customer, data: dict) -> str:
    what = f" for {data['desc']}" if data.get("desc") else ""
    send = f"Create and send to {cust.first_name} on WhatsApp" if cust.phone else "Create (you'll get a message to forward)"
    return (f"*Check this:*\nInvoice for {cust.name}: {naira(data['amount'])}{what}\n\n"
            f"1. {send}\n2. Create only, I'll forward it myself\n0. Cancel")


def _screen_debtors(s, b) -> str:
    rows = rec.debtors(b, 9)
    if not rows:
        _go(s, "menu")
        return "Nobody owes you. Everyone has paid up 🎉" + BACK
    _go(s, "debtors", ids=[r["customer_id"] for r in rows])
    total = sum(r["owed"] for r in rows)
    return (f"*Who owes you* ({naira(total)})\nReply with a number:\n\n"
            + _numbered(f"{r['name']}: {naira(r['owed'])}" + (f" ({r['days']} days)" if r["days"] else "") for r in rows)
            + BACK)


def _screen_debtor(s, b, cust: Customer) -> str:
    invs = list(cust.invoices.filter(status__in=Invoice.OPEN))
    owed = sum(i.balance for i in invs)
    _go(s, "debtor", id=cust.pk)
    return (f"*{cust.name}* owes {naira(owed)} on {len(invs)} invoice{'s' if len(invs) != 1 else ''}\n\n"
            "1. Send a reminder\n2. Record a payment (cash, POS, transfer)\n3. See the invoices" + BACK)


def _remind_customer(b, cust: Customer) -> int:
    from . import notify

    if not cust.phone:
        return 0
    invs = list(cust.invoices.filter(status__in=Invoice.OPEN).order_by("created_at"))
    for inv in invs:
        notify.queue(b, cust.phone, "landed_reminder",
                     [cust.first_name, b.name, naira(inv.balance), inv.ref, notify.pay_url(inv)], inv)
    return len(invs)


def _screen_customers(s, b) -> str:
    recent = _recent_customers(b)
    _go(s, "customers", ids=[c.pk for c in recent])
    if not recent:
        return "*Customers*\nNo customers yet. Type *new* to add one." + BACK
    return ("*Customers*\nReply with a number, type part of a name, or *new* to add one:\n\n"
            + _numbered(c.name for c in recent) + BACK)


def _screen_customer(s, b, cust: Customer) -> str:
    invs = list(cust.invoices.filter(status__in=Invoice.OPEN))
    owed = sum(i.balance for i in invs)
    bought = (Sale.objects.filter(customer=cust, voided=False, is_debt_payment=False).aggregate(t=Sum("amount"))["t"] or 0) \
        + (Payment.objects.filter(customer=cust).exclude(status=Payment.Status.REFUNDED).aggregate(t=Sum("amount"))["t"] or 0)
    last = Sale.objects.filter(customer=cust, voided=False).first()
    _go(s, "customer", id=cust.pk)
    return (f"*{cust.name}*" + (f" · {cust.phone}" if cust.phone else " · no WhatsApp number") + "\n"
            f"Owes you: {naira(owed)}\nCredit with you: {naira(cust.credit_balance)}\nPaid you so far: {naira(bought)}"
            + (f"\nLast sale: {timezone.localtime(last.created_at):%d %b}" if last else "")
            + "\n\n1. New invoice for them\n2. Record a payment from them\n3. Update their WhatsApp number" + BACK)


def _screen_products(s, b) -> str:
    prods = list(Product.objects.filter(business=b, active=True).order_by("name")[:9])
    _go(s, "products", ids=[p.pk for p in prods])
    if not prods:
        return ("*Products & stock*\nNo products yet. Type a product and price to add it, e.g. *Rice 45000*, "
                "or *Rice 45000 20* to track 20 in stock." + BACK)
    low = [p for p in prods if p.low]
    return ("*Products & stock*" + (f" (⚠️ {len(low)} low)" if low else "")
            + "\nReply with a number to update one, or *new* to add:\n\n" + _numbered(_product_line(p) for p in prods) + BACK)


def _screen_settings(s, user) -> str:
    stop = _owner_only(user)
    if stop:
        return stop
    b = user.business
    _go(s, "settings")
    fees = "customer pays" if b.fees_paid_by == b.FeesPaidBy.CUSTOMER else "you pay"
    return ("*Settings*\n"
            f"1. Who pays the fees ({fees})\n"
            f"2. Reminder days ({b.reminder_days or 'off'})\n"
            f"3. Invoice due days ({b.due_days})\n"
            f"4. Evening summary ({'on' if b.daily_summary else 'off'})\n"
            "5. Staff\n"
            "6. Bank account for payouts" + BACK)


def _screen_staff(s, b) -> str:
    from accounts.models import User

    staff = list(User.objects.filter(business=b, is_active=True, role=User.Role.STAFF).order_by("date_joined")[:8])
    _go(s, "staff", ids=[u.pk for u in staff])
    lines = ["1. Add a staff member"] + [f"{n}. Remove {u.name}" for n, u in enumerate(staff, 2)]
    return "*Staff*\n" + "\n".join(lines) + BACK


def _quick_invoice(s, user, raw: str) -> str:
    b = user.business
    stop = _needs_payout(b)
    if stop:
        return stop
    p = parse_invoice(raw)
    if not p:
        return "I couldn't read that. Reply *1* from the menu and I'll walk you through it." + BACK
    try:
        customer = find_or_create_customer(b, p.name, p.phone)
        inv = create_invoice(b, amount=p.amount, customer=customer, description=p.description,
                             created_by=user, send=bool(customer.phone))
    except InvoiceError as e:
        return f"Couldn't create the invoice: {e}" + BACK
    _go(s, "menu")
    return _created_reply(inv, customer)
