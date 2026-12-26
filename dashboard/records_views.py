"""Web pages for sales, expenses, products and stock, and the AI activity log."""
from __future__ import annotations

from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from messaging.parse import parse_amount
from records import services as rec
from records.models import Expense, Product, Sale, Source

from .views import owner_required, seller_required

TABS = [("sales", "Sales"), ("expenses", "Expenses"), ("products", "Products & stock")]


def _kobo(value: str) -> int | None:
    return parse_amount(value or "") if (value or "").strip() else None


@seller_required
def records(request):
    b = request.user.business
    tab = request.GET.get("tab", "sales")
    if tab not in dict(TABS):
        tab = "sales"
    period = request.GET.get("period", "month")
    start, end, label = rec.period_range(period)
    ctx = {"tab": tab, "tabs": TABS, "period": period, "label": label,
           "periods": [("today", "Today"), ("week", "This week"), ("month", "This month"), ("last month", "Last month")],
           "s": rec.summary(b, start, end), "show_profit": request.user.is_owner,
           "channels": Sale.Channel.choices, "categories": Expense.Category.choices}
    if tab == "sales":
        ctx["rows"] = Sale.objects.filter(business=b, created_at__gte=start, created_at__lt=end) \
            .select_related("product", "customer", "recorded_by")[:200]
        ctx["products"] = Product.objects.filter(business=b, active=True)
    elif tab == "expenses":
        ctx["rows"] = Expense.objects.filter(business=b, created_at__gte=start, created_at__lt=end) \
            .select_related("recorded_by")[:200]
    else:
        ctx["rows"] = Product.objects.filter(business=b, active=True).order_by("name")
    return render(request, "dashboard/records.html", ctx)


@seller_required
@require_POST
def sale_add(request):
    b, p = request.user.business, request.POST
    product = Product.objects.filter(business=b, pk=p.get("product") or 0).first()
    try:
        r = rec.record_sale(b, _kobo(p.get("amount")), product=product, quantity=int(p.get("quantity") or 1),
                            channel=p.get("channel") or "cash", customer_name=p.get("customer", "").strip(),
                            description=p.get("description", "").strip(), user=request.user, source=Source.WEB)
        messages.success(request, f"Sale recorded: {r.sale.label}")
    except (rec.RecordError, ValueError) as e:
        messages.error(request, str(e) or "Check the amount and quantity")
    return redirect("/app/records/?tab=sales")


@seller_required
@require_POST
def expense_add(request):
    b, p = request.user.business, request.POST
    amount = _kobo(p.get("amount"))
    try:
        if not amount:
            raise rec.RecordError("Enter the amount")
        rec.record_expense(b, amount, category=p.get("category", ""), note=p.get("note", "").strip(),
                           user=request.user, source=Source.WEB)
        messages.success(request, "Expense recorded")
    except rec.RecordError as e:
        messages.error(request, str(e))
    return redirect("/app/records/?tab=expenses")


@seller_required
@require_POST
def record_void(request, kind: str, pk: int):
    b = request.user.business
    try:
        if kind == "sale":
            rec.void_sale(get_object_or_404(Sale, pk=pk, business=b))
        else:
            rec.void_expense(get_object_or_404(Expense, pk=pk, business=b))
        messages.success(request, "Removed")
    except rec.RecordError as e:
        messages.error(request, str(e))
    return redirect(f"/app/records/?tab={'sales' if kind == 'sale' else 'expenses'}")


@seller_required
@require_POST
def product_save(request):
    b, p = request.user.business, request.POST
    existing = Product.objects.filter(business=b, pk=p.get("id") or 0).first()
    stock = p.get("stock", "").strip()
    try:
        if existing:
            if not request.user.is_owner and _kobo(p.get("price")) != existing.price:
                raise rec.RecordError("Only the owner can change prices")
            existing.name = p.get("name", existing.name).strip() or existing.name
            existing.price = _kobo(p.get("price"))
            existing.unit = p.get("unit", "").strip()
            existing.low_stock_at = int(p.get("low_stock_at") or 0)
            existing.save()
            if stock != "" and int(stock) != (existing.stock if existing.stock is not None else -1):
                rec.set_stock(existing, int(stock))
            messages.success(request, f"{existing.name} saved")
        else:
            prod = rec.add_product(b, p.get("name", ""), _kobo(p.get("price")), stock=int(stock) if stock else None,
                                   unit=p.get("unit", "").strip(), low_stock_at=int(p.get("low_stock_at") or 0))
            messages.success(request, f"{prod.name} added")
    except (rec.RecordError, ValueError) as e:
        messages.error(request, str(e) or "Check the numbers")
    return redirect("/app/records/?tab=products")


@owner_required
@require_POST
def product_remove(request, pk: int):
    prod = get_object_or_404(Product, pk=pk, business=request.user.business)
    prod.active = False
    prod.save(update_fields=["active"])
    messages.success(request, f"{prod.name} removed")
    return redirect("/app/records/?tab=products")


@owner_required
def assistant_log(request):
    from assistant.models import Action

    b = request.user.business
    pending = Action.objects.filter(business=b, status=Action.Status.PENDING).select_related("user")
    rows = Action.objects.filter(business=b).exclude(status=Action.Status.PENDING).select_related("user")[:200]
    return render(request, "dashboard/assistant_log.html", {"pending": pending, "rows": rows})


@owner_required
@require_POST
def assistant_decide(request, pk: int, decision: str):
    from assistant import agent
    from assistant.models import Action

    a = get_object_or_404(Action, pk=pk, business=request.user.business, status=Action.Status.PENDING)
    msg = agent.approve(a, request.user) if decision == "approve" else agent.decline(a)
    messages.success(request, msg)
    return redirect("assistant_log")
