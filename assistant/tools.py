"""What the AI is allowed to do. Each tool wraps a Landed service; nothing here moves money.

kind:
  read    - looks things up, never changes anything
  write   - routine work under the "Manager" setting: done straight away, logged, can be undone
  confirm - needs the owner's yes first (money, bulk messages, prices, settings, cancelling)

Left out on purpose: moving money, changing the payout bank account, deleting old records, and messaging
anyone who isn't already the seller's customer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Callable

from django.db.models import Q
from django.utils import timezone

from payments.models import Customer, Invoice, Payment
from payments.money import naira
from records import services as rec
from records.models import Expense, Product, Sale, Source


class ToolError(Exception):
    """A problem to tell the seller about in plain words."""


@dataclass
class Ctx:
    user: object

    @property
    def business(self):
        return self.user.business

    @property
    def owner(self) -> bool:
        return self.user.is_owner


@dataclass
class Tool:
    name: str
    description: str
    params: dict
    fn: Callable
    kind: str = "read"
    owner_only: bool = False
    required: list = field(default_factory=list)
    describe: Callable | None = None  # args -> plain words, for approvals and the log

    def schema(self) -> dict:
        return {"name": self.name, "description": self.description,
                "input_schema": {"type": "object", "properties": self.params, "required": self.required}}


def _kobo(naira_amount) -> int:
    try:
        v = round(float(str(naira_amount).replace(",", "").replace("₦", "")) * 100)
    except (TypeError, ValueError):
        raise ToolError("I couldn't read that amount.")
    if v <= 0:
        raise ToolError("The amount must be more than ₦0.")
    return v


def _customer(ctx: Ctx, name: str, *, create=False, phone: str | None = None) -> Customer:
    from payments.services.invoicing import find_or_create_customer

    c = rec.find_customer(ctx.business, name)
    if c:
        if phone and not c.phone:
            from accounts.models import normalize_phone

            c.phone = normalize_phone(phone)
            c.save(update_fields=["phone"])
        return c
    if create:
        return find_or_create_customer(ctx.business, " ".join(name.split()).title(), phone)
    raise ToolError(f"I couldn't find a customer called {name}.")


def _invoice(ctx: Ctx, ref: str = "", customer_name: str = "") -> Invoice:
    qs = Invoice.objects.filter(business=ctx.business).select_related("customer")
    if ref:
        digits = "".join(ch for ch in ref if ch.isdigit())
        inv = qs.filter(number=int(digits)).first() if digits else None
        if inv:
            return inv
    if customer_name:
        c = _customer(ctx, customer_name)
        inv = qs.filter(customer=c, status__in=Invoice.OPEN).order_by("-created_at").first() or \
            qs.filter(customer=c).order_by("-created_at").first()
        if inv:
            return inv
    raise ToolError("I couldn't find that invoice.")


# ---------- read ----------

def get_summary(ctx, period="today"):
    return rec.summary_text(ctx.business, period, show_profit=ctx.owner)


def list_debtors(ctx):
    rows = rec.debtors(ctx.business, 20)
    if not rows:
        return "Nobody owes them anything."
    total = sum(r["owed"] for r in rows)
    return f"Total owed: {naira(total)}\n" + "\n".join(
        f"- {r['name']}: {naira(r['owed'])}, oldest {r['days']} days" for r in rows)


def customer_info(ctx, name):
    c = _customer(ctx, name)
    invs = list(c.invoices.filter(status__in=Invoice.OPEN).order_by("created_at"))
    lines = [f"{c.name}, WhatsApp: {c.phone or 'not saved'}", f"Owes: {naira(sum(i.balance for i in invs))}",
             f"Credit held: {naira(c.credit_balance)}"]
    lines += [f"- {i.ref}: {naira(i.balance)} left of {naira(i.amount)}, {i.description or 'no description'}, "
              f"due {i.due_date:%d %b}" for i in invs[:8]]
    last = Sale.objects.filter(customer=c, voided=False).first()
    if last:
        lines.append(f"Last recorded sale: {last.label}, {naira(last.amount)} on {timezone.localtime(last.created_at):%d %b}")
    return "\n".join(lines)


def check_payment(ctx, customer_name="", amount=None, hours=24):
    since = timezone.now() - timedelta(hours=float(hours or 24))
    pays = Payment.objects.filter(business=ctx.business, paid_at__gte=since).exclude(status=Payment.Status.REFUNDED)
    if customer_name:
        c = rec.find_customer(ctx.business, customer_name)
        word = customer_name.split()[0]
        pays = pays.filter(Q(customer=c) | Q(payer_name__icontains=word)) if c else pays.filter(payer_name__icontains=word)
    if amount:
        pays = pays.filter(amount=_kobo(amount))
    found = list(pays.select_related("customer", "invoice")[:5])
    if not found:
        who = f" from {customer_name}" if customer_name else ""
        amt = f" of {naira(_kobo(amount))}" if amount else ""
        return (f"NO payment{amt}{who} has landed in the last {hours} hours through Landed. A screenshot or 'I've "
                "sent it' is not proof; tell the seller not to release goods until Landed confirms.")
    return "Confirmed by the bank through Landed:\n" + "\n".join(
        f"- {naira(p.amount)} from {p.customer.name if p.customer else p.payer_name} at "
        f"{timezone.localtime(p.paid_at):%d %b %H:%M}" + (f" for {p.invoice.ref}" if p.invoice else "") for p in found)


def recent_payments(ctx, limit=5):
    pays = Payment.objects.filter(business=ctx.business).select_related("customer", "invoice")[:min(int(limit or 5), 15)]
    if not pays:
        return "No payments yet."
    return "\n".join(f"- {timezone.localtime(p.paid_at):%d %b %H:%M}: {naira(p.amount)} from "
                     f"{p.customer.name if p.customer else p.payer_name}" + (f" ({p.invoice.ref})" if p.invoice else "")
                     + (" [not matched yet]" if p.status == Payment.Status.UNMATCHED else "") for p in pays)


def payout_status(ctx):
    from messaging.bot import _payouts_text

    return _payouts_text(ctx.business)


def list_products(ctx, query=""):
    qs = Product.objects.filter(business=ctx.business, active=True)
    if query:
        qs = qs.filter(name__icontains=query)
    prods = list(qs.order_by("name")[:40])
    if not prods:
        return "No products saved" + (f" matching '{query}'." if query else ".")
    return "\n".join(f"- {p.name}: " + (naira(p.price) if p.price else "no price")
                     + (f", {p.stock} in stock" + (" (LOW)" if p.low else "") if p.tracks_stock else "") for p in prods)


# ---------- write (routine) ----------

def record_sale(ctx, item="", amount=None, quantity=1, channel="cash", customer_name="", product_name=""):
    b = ctx.business
    product = rec.find_product(b, product_name or item) if (product_name or item) else None
    desc = "" if product and (item or "").strip().lower() in ("", product.name.lower()) else (item or "")
    customer = _customer(ctx, customer_name, create=True) if customer_name else None
    try:
        r = rec.record_sale(b, _kobo(amount) if amount else None, product=product, quantity=int(quantity or 1),
                            channel=(channel or "cash").lower(), customer=customer, description=desc,
                            user=ctx.user, source=Source.AI)
    except rec.RecordError as e:
        raise ToolError(str(e))
    s = r.sale
    out = f"Recorded sale #{s.pk}: {s.label}, {naira(s.amount)}, paid by {s.get_channel_display()}"
    if r.invoice:
        out += f". {s.customer.name} now owes {naira(r.invoice.balance)} ({r.invoice.ref})"
    if product and product.tracks_stock:
        out += f". {product.name} left in stock: {Product.objects.get(pk=product.pk).stock}"
    if r.low_stock:
        out += " (LOW STOCK)"
    return out


def record_expense(ctx, amount, note="", category=""):
    try:
        x = rec.record_expense(ctx.business, _kobo(amount), category=category or "", note=note or "",
                               user=ctx.user, source=Source.AI)
    except rec.RecordError as e:
        raise ToolError(str(e))
    return f"Recorded expense #{x.pk}: {naira(x.amount)}, {x.get_category_display()}" + (f" ({x.note})" if x.note else "")


def record_debt_payment(ctx, customer_name, amount, channel="cash"):
    c = _customer(ctx, customer_name)
    try:
        paid = rec.record_debt_payment(ctx.business, c, _kobo(amount), channel=(channel or "cash").lower(),
                                       user=ctx.user, source=Source.AI)
    except rec.RecordError as e:
        raise ToolError(str(e))
    left = sum(i.balance for i in c.invoices.filter(status__in=Invoice.OPEN))
    return (f"Recorded {naira(_kobo(amount))} from {c.name}" + (f" against {', '.join(i.ref for i in paid)}" if paid else "")
            + f". They now owe {naira(left)}.")


def add_customer(ctx, name, phone=""):
    c = _customer(ctx, name, create=True, phone=phone or None)
    return f"Saved customer {c.name}" + (f", WhatsApp {c.phone}" if c.phone else ", no WhatsApp number")


def create_invoice(ctx, customer_name, amount, description="", phone="", send=False):
    from messaging.notify import pay_url
    from payments.services.invoicing import InvoiceError, create_invoice as _create

    c = _customer(ctx, customer_name, create=True, phone=phone or None)
    try:
        inv = _create(ctx.business, amount=_kobo(amount), customer=c, description=description or "",
                      created_by=ctx.user, send=bool(send and c.phone))
    except InvoiceError as e:
        raise ToolError(str(e))
    sent = " and sent it to them on WhatsApp" if send and c.phone else ""
    return f"Created {inv.ref} for {c.name}, {naira(inv.amount)}{sent}. Pay link: {pay_url(inv)}"


def send_reminder(ctx, customer_name):
    from messaging.bot import _remind_customer

    c = _customer(ctx, customer_name)
    if not c.phone:
        raise ToolError(f"{c.name} has no WhatsApp number saved, so I can't remind them.")
    n = _remind_customer(ctx.business, c)
    if not n:
        return f"{c.name} doesn't owe anything, so no reminder was sent."
    return f"Sent {c.name} a reminder for {n} open invoice{'s' if n != 1 else ''}."


def add_product(ctx, name, price=None, stock=None, unit="", low_stock_at=0):
    try:
        p = rec.add_product(ctx.business, name, _kobo(price) if price else None,
                            stock=int(stock) if stock not in (None, "") else None, unit=unit or "",
                            low_stock_at=int(low_stock_at or 0))
    except rec.RecordError as e:
        raise ToolError(str(e))
    return f"Saved product {p.name}" + (f" at {naira(p.price)}" if p.price else "") + \
        (f", {p.stock} in stock" if p.tracks_stock else "")


def update_stock(ctx, product_name, add=None, set_to=None):
    p = rec.find_product(ctx.business, product_name)
    if not p:
        raise ToolError(f"I couldn't find a product called {product_name}.")
    if set_to not in (None, ""):
        p = rec.set_stock(p, int(set_to))
    elif add not in (None, ""):
        p = rec.add_stock(p, int(add))
    else:
        raise ToolError("Say how many came in, or how many there are now.")
    return f"{p.name}: {p.stock} in stock now."


def undo_last(ctx):
    try:
        return rec.undo_last(ctx.business, ctx.user)
    except rec.RecordError as e:
        raise ToolError(str(e))


# ---------- confirm (owner's yes first) ----------

def remind_all_debtors(ctx):
    from messaging.bot import _remind_customer

    sent = 0
    for r in rec.debtors(ctx.business, 50):
        c = Customer.objects.get(pk=r["customer_id"])
        if c.phone and _remind_customer(ctx.business, c):
            sent += 1
    return f"Sent reminders to {sent} customer{'s' if sent != 1 else ''}."


def update_price(ctx, product_name, price):
    p = rec.find_product(ctx.business, product_name)
    if not p:
        raise ToolError(f"I couldn't find a product called {product_name}.")
    old, p.price = p.price, _kobo(price)
    p.save(update_fields=["price"])
    return f"{p.name}: {naira(old) + ' -> ' if old else ''}{naira(p.price)}"


def cancel_invoice(ctx, invoice_ref="", customer_name=""):
    from payments.services.invoicing import InvoiceError, cancel_invoice as _cancel

    inv = _invoice(ctx, invoice_ref, customer_name)
    try:
        _cancel(inv)
    except InvoiceError as e:
        raise ToolError(str(e))
    return f"Cancelled {inv.ref}."


def resolve_overpayment(ctx, invoice_ref, decision):
    from payments.services import matching

    inv = _invoice(ctx, invoice_ref)
    try:
        matching.resolve_excess(inv, decision, actor=ctx.user)
    except matching.ActionError as e:
        raise ToolError(str(e))
    return f"{inv.ref}: extra marked as {'refunded' if decision == 'refund' else 'credit for the customer'}."


def update_settings(ctx, fees_paid_by=None, reminder_days=None, due_days=None, daily_summary=None):
    b = ctx.business
    changed = []
    if fees_paid_by in ("seller", "customer"):
        b.fees_paid_by = fees_paid_by
        changed.append(f"fees paid by {fees_paid_by}")
    if reminder_days is not None:
        days = [d.strip() for d in str(reminder_days).split(",") if d.strip()]
        if days and not all(d.isdigit() and 0 < int(d) <= 90 for d in days):
            raise ToolError("Reminder days must be whole days like 2,5,10.")
        b.reminder_days = ",".join(str(int(d)) for d in sorted(set(days), key=int))
        changed.append(f"reminders on days {b.reminder_days or 'none'}")
    if due_days is not None:
        b.due_days = max(0, min(int(due_days), 365))
        changed.append(f"invoices due after {b.due_days} days")
    if daily_summary is not None:
        b.daily_summary = bool(daily_summary)
        changed.append(f"evening summary {'on' if b.daily_summary else 'off'}")
    if not changed:
        raise ToolError("Nothing to change.")
    b.save()
    return "Updated: " + ", ".join(changed) + "."


def add_staff(ctx, name, phone):
    from accounts.services import StaffError, add_staff as _add

    try:
        u = _add(ctx.business, name, phone)
    except StaffError as e:
        raise ToolError(str(e))
    return f"{u.name} can now use Landed from their WhatsApp ({u.phone})."


NAIRA = {"type": "number", "description": "Amount in naira, e.g. 45000 for ₦45,000 ('45k' = 45000)"}
CHANNEL = {"type": "string", "enum": ["cash", "pos", "transfer", "credit"],
           "description": "How the customer paid. 'credit' = they will pay later (creates a debt). 'transfer' here "
                          "means a transfer straight to the seller's own account, outside Landed."}
PERIOD = {"type": "string", "enum": ["today", "yesterday", "week", "last week", "month", "last month"]}
S = {"type": "string"}

TOOLS: list[Tool] = [
    Tool("get_summary", "Money in, spent, profit, owed, best sellers and low stock for a period.", {"period": PERIOD},
         get_summary),
    Tool("list_debtors", "Everyone who owes the business money, biggest first.", {}, list_debtors),
    Tool("customer_info", "One customer's details: phone, what they owe, open invoices, last sale.", {"name": S},
         customer_info, required=["name"]),
    Tool("check_payment", "Check whether a payment really landed through Landed (bank-confirmed). Use this when the "
         "seller asks 'did X pay?' or shows a transfer screenshot.",
         {"customer_name": S, "amount": NAIRA, "hours": {"type": "number", "description": "How far back to look"}},
         check_payment),
    Tool("recent_payments", "The latest payments received through Landed.", {"limit": {"type": "integer"}},
         recent_payments),
    Tool("payout_status", "Money on its way from Paystack to the seller's bank, and what's been sent.", {},
         payout_status),
    Tool("list_products", "Saved products with prices and stock.", {"query": S}, list_products),
    Tool("record_sale", "Record a sale the seller made (cash, POS, their own transfer, or on credit). Don't use this "
         "for payments made through a Landed pay link; those record themselves.",
         {"item": {"type": "string", "description": "What was sold, e.g. '2 bags of rice'"}, "amount": NAIRA,
          "quantity": {"type": "integer"}, "channel": CHANNEL, "customer_name": S,
          "product_name": {"type": "string", "description": "A saved product name, if it matches one"}},
         record_sale, kind="write", required=["channel"],
         describe=lambda a: f"Record a sale: {a.get('item') or a.get('product_name')}, ₦{a.get('amount')}"),
    Tool("record_expense", "Record money the business spent.",
         {"amount": NAIRA, "note": S, "category": {"type": "string", "enum": list(Expense.Category.values)}},
         record_expense, kind="write", required=["amount"],
         describe=lambda a: f"Record an expense: ₦{a.get('amount')} {a.get('note', '')}"),
    Tool("record_debt_payment", "A customer paid off (part of) what they owe, in cash, POS or a direct transfer.",
         {"customer_name": S, "amount": NAIRA, "channel": {"type": "string", "enum": ["cash", "pos", "transfer"]}},
         record_debt_payment, kind="write", required=["customer_name", "amount"],
         describe=lambda a: f"Record ₦{a.get('amount')} paid by {a.get('customer_name')}"),
    Tool("add_customer", "Save a customer and their WhatsApp number.", {"name": S, "phone": S}, add_customer,
         kind="write", required=["name"]),
    Tool("create_invoice", "Create an invoice with a pay link. Set send=true to send it to the customer on WhatsApp "
         "(needs the owner's yes).", {"customer_name": S, "amount": NAIRA, "description": S, "phone": S,
                                      "send": {"type": "boolean"}},
         create_invoice, kind="write", required=["customer_name", "amount"],
         describe=lambda a: f"Send {a.get('customer_name')} an invoice for ₦{a.get('amount')}"
                            + (f" ({a['description']})" if a.get("description") else "")),
    Tool("send_reminder", "Send one customer a polite payment reminder on WhatsApp.", {"customer_name": S},
         send_reminder, kind="write", required=["customer_name"],
         describe=lambda a: f"Remind {a.get('customer_name')} to pay"),
    Tool("add_product", "Save a product with its price, and stock if they track it.",
         {"name": S, "price": NAIRA, "stock": {"type": "integer"}, "unit": S, "low_stock_at": {"type": "integer"}},
         add_product, kind="write", required=["name"], describe=lambda a: f"Add product {a.get('name')}"),
    Tool("update_stock", "New stock came in (add) or correct the count (set_to).",
         {"product_name": S, "add": {"type": "integer"}, "set_to": {"type": "integer"}}, update_stock,
         kind="write", required=["product_name"], describe=lambda a: f"Update stock for {a.get('product_name')}"),
    Tool("undo_last", "Undo the last sale or expense this person recorded.", {}, undo_last, kind="write",
         describe=lambda a: "Undo the last record"),
    Tool("remind_all_debtors", "Send a payment reminder to everyone who owes.", {}, remind_all_debtors,
         kind="confirm", owner_only=True, describe=lambda a: "Send reminders to everyone who owes you"),
    Tool("update_price", "Change a product's price.", {"product_name": S, "price": NAIRA}, update_price,
         kind="confirm", owner_only=True, required=["product_name", "price"],
         describe=lambda a: f"Change the price of {a.get('product_name')} to ₦{a.get('price')}"),
    Tool("cancel_invoice", "Cancel an unpaid invoice.", {"invoice_ref": S, "customer_name": S}, cancel_invoice,
         kind="confirm", owner_only=True,
         describe=lambda a: f"Cancel invoice {a.get('invoice_ref') or 'for ' + str(a.get('customer_name'))}"),
    Tool("resolve_overpayment", "Decide what happens to money a customer overpaid: refund (seller sends it back) or "
         "credit (kept for their next invoice).",
         {"invoice_ref": S, "decision": {"type": "string", "enum": ["refund", "credit"]}}, resolve_overpayment,
         kind="confirm", owner_only=True, required=["invoice_ref", "decision"],
         describe=lambda a: f"Mark the extra on {a.get('invoice_ref')} as {a.get('decision')}"),
    Tool("update_settings", "Change business settings: who pays the fees, reminder days, invoice due days, evening summary.",
         {"fees_paid_by": {"type": "string", "enum": ["seller", "customer"]}, "reminder_days": S,
          "due_days": {"type": "integer"}, "daily_summary": {"type": "boolean"}}, update_settings,
         kind="confirm", owner_only=True, describe=lambda a: "Change settings: " + ", ".join(
             f"{k.replace('_', ' ')} = {v}" for k, v in a.items())),
    Tool("add_staff", "Give a staff member access to Landed from their own WhatsApp.", {"name": S, "phone": S},
         add_staff, kind="confirm", owner_only=True, required=["name", "phone"],
         describe=lambda a: f"Give {a.get('name')} ({a.get('phone')}) staff access"),
]
BY_NAME = {t.name: t for t in TOOLS}
STAFF_HIDDEN = {"get_summary"}  # staff get a version without profit (handled inside), others are owner_only


def needs_confirmation(tool: Tool, args: dict) -> bool:
    if tool.kind == "confirm":
        return True
    return tool.name == "create_invoice" and bool(args.get("send"))
