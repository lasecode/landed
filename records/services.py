"""Recording sales, expenses and stock, and summarising a period. Used by the WhatsApp menu, the web and the AI."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone

from payments.models import Customer, Invoice, Payment
from payments.services.invoicing import InvoiceError, create_invoice, find_or_create_customer

from .models import Expense, Product, Sale, Source, StockMove


class RecordError(Exception):
    pass


# ---------- products ----------

def find_product(business, name: str) -> Product | None:
    name = (name or "").strip()
    if not name:
        return None
    qs = Product.objects.filter(business=business, active=True)
    return (qs.filter(name__iexact=name).first() or qs.filter(name__icontains=name).first()
            or (qs.filter(name__icontains=name.rstrip("s")).first() if len(name) > 3 else None))


def add_product(business, name: str, price: int | None = None, *, stock: int | None = None, unit: str = "",
                low_stock_at: int = 0) -> Product:
    name = " ".join(name.split())[:120]
    if len(name) < 2:
        raise RecordError("Give the product a name.")
    existing = Product.objects.filter(business=business, name__iexact=name).first()
    if existing:
        existing.active = True
        if price is not None:
            existing.price = price
        if stock is not None:
            existing.stock = stock
        if unit:
            existing.unit = unit
        existing.save()
        return existing
    return Product.objects.create(business=business, name=name, price=price, stock=stock, unit=unit,
                                  low_stock_at=low_stock_at)


@transaction.atomic
def add_stock(product: Product, quantity: int, *, reason=StockMove.Reason.RESTOCK) -> Product:
    p = Product.objects.select_for_update().get(pk=product.pk)
    p.stock = (p.stock or 0) + quantity
    p.save(update_fields=["stock"])
    StockMove.objects.create(product=p, change=quantity, reason=reason)
    return p


@transaction.atomic
def set_stock(product: Product, count: int) -> Product:
    p = Product.objects.select_for_update().get(pk=product.pk)
    change = count - (p.stock or 0)
    p.stock = count
    p.save(update_fields=["stock"])
    StockMove.objects.create(product=p, change=change, reason=StockMove.Reason.ADJUST)
    return p


def low_stock(business) -> list[Product]:
    return list(Product.objects.filter(business=business, active=True, stock__isnull=False,
                                       stock__lte=F("low_stock_at")).order_by("stock"))


# ---------- sales ----------

@dataclass
class SaleResult:
    sale: Sale
    low_stock: Product | None = None
    invoice: Invoice | None = None


@transaction.atomic
def record_sale(business, amount: int | None, *, product: Product | None = None, quantity: int = 1,
                channel: str = Sale.Channel.CASH, customer: Customer | None = None, customer_name: str = "",
                description: str = "", user=None, source=Source.WHATSAPP, send_invoice: bool = False,
                due_date=None) -> SaleResult:
    quantity = max(int(quantity or 1), 1)
    if amount is None:
        if not (product and product.price):
            raise RecordError("How much was it? Give the amount.")
        amount = product.price * quantity
    if amount <= 0:
        raise RecordError("The amount must be more than ₦0.")
    if channel not in Sale.Channel.values:
        raise RecordError("Say how they paid: cash, POS, transfer or credit.")
    if customer is None and customer_name:
        customer = find_or_create_customer(business, customer_name)
    invoice = None
    if channel == Sale.Channel.CREDIT:
        if customer is None:
            raise RecordError("Who is buying on credit? Give the customer's name.")
        what = description or (f"{quantity} × {product.name}" if product else "")
        try:
            invoice = create_invoice(business, amount=amount, customer=customer, description=what,
                                     due_date=due_date, created_by=user, send=send_invoice and bool(customer.phone),
                                     record_only=True)
        except InvoiceError as e:
            raise RecordError(str(e)) from e
    sale = Sale.objects.create(business=business, product=product, quantity=quantity, description=description[:200],
                               amount=amount, channel=channel, customer=customer, invoice=invoice,
                               recorded_by=user, source=source)
    low = None
    if product is not None and product.tracks_stock:
        p = Product.objects.select_for_update().get(pk=product.pk)
        p.stock = p.stock - quantity
        p.save(update_fields=["stock"])
        StockMove.objects.create(product=p, change=-quantity, reason=StockMove.Reason.SALE, sale=sale)
        low = p if p.low else None
    return SaleResult(sale, low, invoice)


@transaction.atomic
def record_debt_payment(business, customer: Customer, amount: int, *, channel=Sale.Channel.CASH, user=None,
                        source=Source.WHATSAPP) -> list[Invoice]:
    """A customer paid an old debt in cash/POS/outside transfer: clear their oldest open invoices."""
    from payments.services.matching import apply_to_invoice

    if amount <= 0:
        raise RecordError("The amount must be more than ₦0.")
    if channel not in Sale.MONEY_IN:
        raise RecordError("Say how they paid: cash, POS or transfer.")
    paid, remaining = [], amount
    for inv in customer.invoices.filter(status__in=Invoice.OPEN).order_by("created_at", "id"):
        if remaining <= 0:
            break
        part = min(remaining, inv.balance)
        apply_to_invoice(inv, None, part, actor=user, notify_parties=False)
        Sale.objects.create(business=business, customer=customer, invoice=inv, amount=part, channel=channel,
                            is_debt_payment=True, description=f"Payment for {inv.ref}", recorded_by=user,
                            source=source)
        paid.append(inv)
        remaining -= part
    if remaining > 0:
        Sale.objects.create(business=business, customer=customer, amount=remaining, channel=channel,
                            is_debt_payment=True, description="Payment (more than they owed)", recorded_by=user,
                            source=source)
    return paid


# ---------- expenses ----------

CATEGORY_WORDS = {
    Expense.Category.STOCK: ["stock", "goods", "restock", "supplier", "market", "buy", "bought", "wholesale"],
    Expense.Category.TRANSPORT: ["transport", "delivery", "dispatch", "bike", "okada", "keke", "uber", "bolt", "logistics"],
    Expense.Category.FUEL: ["fuel", "petrol", "diesel", "gen", "generator", "nepa", "light", "electric", "power"],
    Expense.Category.RENT: ["rent", "shop", "space"],
    Expense.Category.STAFF: ["salary", "salaries", "wage", "staff", "worker", "boy", "girl", "apprentice"],
    Expense.Category.DATA: ["data", "airtime", "recharge", "internet"],
    Expense.Category.PACKAGING: ["pack", "packaging", "nylon", "bag", "box", "carton", "wrap"],
    Expense.Category.MARKETING: ["ads", "advert", "promo", "marketing", "instagram", "boost"],
    Expense.Category.FEES: ["fee", "charges", "bank", "pos charge"],
}


def guess_category(text: str) -> str:
    t = (text or "").lower()
    for cat, words in CATEGORY_WORDS.items():
        if any(w in t for w in words):
            return cat
    return Expense.Category.OTHER


def record_expense(business, amount: int, *, category: str = "", note: str = "", user=None,
                   source=Source.WHATSAPP) -> Expense:
    if amount <= 0:
        raise RecordError("The amount must be more than ₦0.")
    category = category if category in Expense.Category.values else guess_category(note)
    return Expense.objects.create(business=business, amount=amount, category=category, note=note[:200],
                                  recorded_by=user, source=source)


# ---------- undo ----------

@transaction.atomic
def void_sale(sale: Sale) -> None:
    if sale.voided:
        return
    if sale.invoice_id and sale.channel == Sale.Channel.CREDIT:
        inv = Invoice.objects.select_for_update().get(pk=sale.invoice_id)
        if inv.amount_paid:
            raise RecordError(f"{inv.ref} already has payments, so this sale can't be undone.")
        inv.status = Invoice.Status.CANCELLED
        inv.save(update_fields=["status"])
    if sale.is_debt_payment:
        raise RecordError("A debt payment can't be undone here. Fix it on the web dashboard.")
    if sale.product_id:
        moved = StockMove.objects.filter(sale=sale, reason=StockMove.Reason.SALE).first()
        if moved:
            p = Product.objects.select_for_update().get(pk=sale.product_id)
            p.stock = (p.stock or 0) + sale.quantity
            p.save(update_fields=["stock"])
            StockMove.objects.create(product=p, change=sale.quantity, reason=StockMove.Reason.UNDO, sale=sale)
    sale.voided = True
    sale.save(update_fields=["voided"])


def void_expense(expense: Expense) -> None:
    expense.voided = True
    expense.save(update_fields=["voided"])


def undo_last(business, user, within_minutes: int = 60 * 24) -> str:
    """Undo the newest sale or expense this person recorded in the last day."""
    since = timezone.now() - timedelta(minutes=within_minutes)
    sale = Sale.objects.filter(business=business, recorded_by=user, voided=False, is_debt_payment=False,
                               created_at__gte=since).first()
    exp = Expense.objects.filter(business=business, recorded_by=user, voided=False, created_at__gte=since).first()
    target = max([x for x in (sale, exp) if x], key=lambda x: x.created_at, default=None)
    if target is None:
        raise RecordError("There's nothing recent to undo.")
    from payments.money import naira

    if isinstance(target, Sale):
        void_sale(target)
        return f"Undone: sale of {naira(target.amount)} ({target.label})."
    void_expense(target)
    return f"Undone: expense of {naira(target.amount)} ({target.get_category_display().lower()})."


# ---------- summaries ----------

def _day_start(d: date) -> datetime:
    return timezone.make_aware(datetime.combine(d, time.min))


def period_range(period: str, today: date | None = None) -> tuple[datetime, datetime, str]:
    today = today or timezone.localdate()
    p = (period or "today").lower()
    if p == "yesterday":
        d = today - timedelta(days=1)
        return _day_start(d), _day_start(today), "Yesterday"
    if p in ("week", "this week"):
        start = today - timedelta(days=today.weekday())
        return _day_start(start), _day_start(today + timedelta(days=1)), "This week"
    if p in ("last week",):
        start = today - timedelta(days=today.weekday() + 7)
        return _day_start(start), _day_start(start + timedelta(days=7)), "Last week"
    if p in ("month", "this month"):
        start = today.replace(day=1)
        return _day_start(start), _day_start(today + timedelta(days=1)), today.strftime("%B")
    if p in ("last month",):
        end = today.replace(day=1)
        start = (end - timedelta(days=1)).replace(day=1)
        return _day_start(start), _day_start(end), start.strftime("%B")
    return _day_start(today), _day_start(today + timedelta(days=1)), "Today"


def summary(business, start: datetime, end: datetime) -> dict:
    sales = Sale.objects.filter(business=business, voided=False, created_at__gte=start, created_at__lt=end)
    pays = Payment.objects.filter(business=business, paid_at__gte=start, paid_at__lt=end) \
        .exclude(status=Payment.Status.REFUNDED)
    by_channel = {c: sales.filter(channel=c).aggregate(t=Sum("amount"))["t"] or 0 for c in Sale.Channel.values}
    landed = pays.aggregate(t=Sum("amount"))["t"] or 0
    money_in = landed + by_channel["cash"] + by_channel["pos"] + by_channel["transfer"]
    spent = Expense.objects.filter(business=business, voided=False, created_at__gte=start, created_at__lt=end) \
        .aggregate(t=Sum("amount"))["t"] or 0
    owed = Invoice.objects.filter(business=business, status__in=Invoice.OPEN) \
        .aggregate(t=Sum(F("amount") - F("amount_paid")))["t"] or 0
    top = list(sales.filter(product__isnull=False, is_debt_payment=False).values("product__name")
               .annotate(total=Sum("amount"), qty=Sum("quantity")).order_by("-total")[:3])
    top_exp = list(Expense.objects.filter(business=business, voided=False, created_at__gte=start, created_at__lt=end)
                   .values("category").annotate(total=Sum("amount")).order_by("-total")[:3])
    return {
        "money_in": money_in, "landed": landed, "cash": by_channel["cash"], "pos": by_channel["pos"],
        "transfer": by_channel["transfer"], "credit": by_channel["credit"], "spent": spent,
        "profit": money_in - spent, "owed": owed, "payments": pays.count(),
        "sales": sales.filter(is_debt_payment=False).count(), "top": top,
        "top_expenses": [{"category": dict(Expense.Category.choices)[e["category"]], "total": e["total"]}
                         for e in top_exp],
        "low_stock": low_stock(business),
    }


def summary_text(business, period: str = "today", *, show_profit: bool = True) -> str:
    from payments.money import naira

    start, end, label = period_range(period)
    s = summary(business, start, end)
    lines = [f"*{label}*", f"Money in: {naira(s['money_in'])}"]
    parts = [f"Landed transfers {naira(s['landed'])}" if s["landed"] else "",
             f"cash {naira(s['cash'])}" if s["cash"] else "", f"POS {naira(s['pos'])}" if s["pos"] else "",
             f"other transfers {naira(s['transfer'])}" if s["transfer"] else ""]
    parts = [p for p in parts if p]
    if parts:
        lines.append("  (" + ", ".join(parts) + ")")
    if s["credit"]:
        lines.append(f"Sold on credit: {naira(s['credit'])}")
    if show_profit:
        lines.append(f"Spent: {naira(s['spent'])}")
        lines.append(f"Profit: {naira(s['profit'])}")
    lines.append(f"Still owed to you: {naira(s['owed'])}")
    if s["top"]:
        lines.append("Best sellers: " + ", ".join(f"{t['product__name']} ({naira(t['total'])})" for t in s["top"]))
    if s["low_stock"]:
        lines.append("⚠️ Low stock: " + ", ".join(f"{p.name} ({p.stock} left)" for p in s["low_stock"][:5]))
    return "\n".join(lines)


def debtors(business, limit: int = 20) -> list[dict]:
    from django.db.models import Min

    rows = (Invoice.objects.filter(business=business, status__in=Invoice.OPEN, customer__isnull=False)
            .values("customer_id", "customer__name")
            .annotate(owed=Sum(F("amount") - F("amount_paid")), oldest=Min("created_at"))
            .order_by("-owed")[:limit])
    today = timezone.localdate()
    return [{"customer_id": r["customer_id"], "name": r["customer__name"], "owed": r["owed"],
             "days": (today - timezone.localtime(r["oldest"]).date()).days} for r in rows]


def find_customer(business, name: str) -> Customer | None:
    name = (name or "").strip()
    if not name:
        return None
    qs = Customer.objects.filter(business=business)
    return qs.filter(name__iexact=name).first() or qs.filter(name__icontains=name).first() or \
        qs.filter(Q(name__istartswith=name.split()[0])).first()


def send_daily_summaries(today=None) -> int:
    """Evening summary to each owner who had activity today and hasn't turned it off."""
    from accounts.models import Business
    from messaging import notify
    from payments.money import naira

    start, end, _ = period_range("today", today)
    sent = 0
    for b in Business.objects.filter(daily_summary=True, status=Business.Status.ACTIVE):
        active = (Sale.objects.filter(business=b, created_at__gte=start, created_at__lt=end).exists()
                  or Expense.objects.filter(business=b, created_at__gte=start, created_at__lt=end).exists()
                  or Payment.objects.filter(business=b, paid_at__gte=start, paid_at__lt=end).exists())
        if not active:
            continue
        s = summary(b, start, end)
        label = timezone.localtime(start).strftime("%A %d %B")
        notify.queue(b, b.alert_number, "landed_daily_summary",
                     [label, naira(s["money_in"]), naira(s["spent"]), naira(s["profit"]), naira(s["owed"])])
        sent += 1
    return sent
