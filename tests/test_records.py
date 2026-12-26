"""Sales, expenses, products and stock, from the WhatsApp menu and the services."""
import pytest

from accounts.models import User
from messaging.bot import handle
from payments.models import Invoice
from payments.services.invoicing import create_invoice, find_or_create_customer
from records import services as rec
from records.models import Expense, Product, Sale

from .conftest import make_seller

pytestmark = pytest.mark.django_db


def test_quick_sale_with_product_and_stock(seller):
    b, u = seller
    rec.add_product(b, "Rice", 4_500_000, stock=5, low_stock_at=2)
    r = handle(u, "sold 2 rice 90k cash")
    assert "Recorded" in r and "₦90,000" in r and "Rice left: 3" in r
    s = Sale.objects.get()
    assert s.product.name == "Rice" and s.quantity == 2 and s.channel == "cash"
    r = handle(u, "sold 1 rice transfer")  # price taken from the product
    assert "₦45,000" in r and "running low" in r
    assert Product.objects.get().stock == 2


def test_sale_menu_flow_and_credit(seller):
    b, u = seller
    rec.add_product(b, "Noodles carton", 900_000)
    handle(u, "menu")
    assert "1. Noodles carton" in handle(u, "2")
    assert "How many" in handle(u, "1")
    assert "₦18,000" in handle(u, "2")
    assert "Who bought on credit" in handle(u, "4")
    r = handle(u, "Chidi Okeke")
    assert "Chidi Okeke now owes you ₦18,000" in r
    inv = Invoice.objects.get()
    assert inv.customer.name == "Chidi Okeke" and inv.status == Invoice.Status.UNPAID
    assert Sale.objects.get().invoice == inv


def test_credit_sale_without_payout_setup_still_records_debt(db):
    b, u = make_seller(phone="08030000077", payout=False)
    r = handle(u, "sold carton 12000 credit")
    assert "Who bought on credit" in r
    assert "now owes you ₦12,000" in handle(u, "Ada")


def test_debt_paid_in_cash_clears_invoice(seller):
    b, u = seller
    c = find_or_create_customer(b, "Kemi", "08035550000")
    inv = create_invoice(b, amount=2_000_000, customer=c, send=False)
    handle(u, "menu")
    handle(u, "5")
    assert "Record a payment" in handle(u, "1")
    handle(u, "2")
    r = handle(u, "15k cash")
    assert "Recorded ₦15,000 from Kemi" in r and "now owe ₦5,000" in r
    inv.refresh_from_db()
    assert inv.amount_paid == 1_500_000 and inv.status == Invoice.Status.PART_PAID
    assert rec.summary(b, *rec.period_range("today")[:2])["cash"] == 1_500_000


def test_expense_and_undo(seller):
    b, u = seller
    r = handle(u, "spent 5k fuel for gen")
    assert "₦5,000" in r and "fuel and power" in r
    assert Expense.objects.get().category == "fuel"
    assert "Undone" in handle(u, "undo")
    assert Expense.objects.get().voided
    assert "nothing recent to undo" in handle(u, "undo")


def test_undo_sale_restores_stock(seller):
    b, u = seller
    rec.add_product(b, "Eggs crate", 450_000, stock=10)
    handle(u, "sold 3 eggs crate 13500 pos")
    assert Product.objects.get().stock == 7
    handle(u, "undo")
    assert Product.objects.get().stock == 10 and Sale.objects.get().voided


def test_summary_counts_everything(seller):
    b, u = seller
    handle(u, "sold rice 50000 cash")
    handle(u, "sold oil 20000 pos")
    handle(u, "spent 10000 transport")
    r = handle(u, "today")
    assert "Money in: ₦70,000" in r and "Spent: ₦10,000" in r and "Profit: ₦60,000" in r


def test_staff_do_not_see_profit_or_settings(seller):
    b, u = seller
    staff = User.objects.create_user("08030000055", None, name="Emeka", business=b, role=User.Role.STAFF)
    handle(staff, "sold rice 50000 cash")
    r = handle(staff, "today")
    assert "Money in" in r and "Profit" not in r
    handle(staff, "menu")
    assert "Only the business owner" in handle(staff, "9")


def test_products_menu_add_and_restock(seller):
    b, u = seller
    handle(u, "menu")
    handle(u, "7")
    assert "Saved: Garri" in handle(u, "Garri 3000 40")
    p = Product.objects.get()
    assert p.price == 300_000 and p.stock == 40
    handle(u, "menu")
    handle(u, "7")
    handle(u, "1")
    handle(u, "1")
    assert "Garri: 50 in stock" in handle(u, "10")


def test_settings_reminders_and_staff(seller):
    b, u = seller
    handle(u, "menu")
    assert "*Settings*" in handle(u, "9")
    handle(u, "2")
    assert "Reminders: 3,7" in handle(u, "7, 3")
    b.refresh_from_db()
    assert b.reminder_days == "3,7"
    handle(u, "menu")
    handle(u, "9")
    handle(u, "5")
    handle(u, "1")
    assert "Emeka Obi can now use Landed" in handle(u, "Emeka Obi 08031234567")
    assert User.objects.get(phone="2348031234567").role == User.Role.STAFF


def test_cancel_invoice_from_whatsapp(seller):
    b, u = seller
    c = find_or_create_customer(b, "Bola", "08035551111")
    inv = create_invoice(b, amount=500_000, customer=c, send=False)
    handle(u, "menu")
    handle(u, "5")
    handle(u, "1")
    handle(u, "3")
    handle(u, "1")
    assert "Cancel INV-101" in handle(u, "4")
    assert "cancelled" in handle(u, "1")
    inv.refresh_from_db()
    assert inv.status == Invoice.Status.CANCELLED


def test_daily_summary_only_for_active_owners(seller):
    from messaging.models import Notification

    b, u = seller
    quiet, _ = make_seller(phone="08030000066", business="Quiet Shop")
    handle(u, "sold rice 50000 cash")
    handle(u, "spent 5000 transport")
    assert rec.send_daily_summaries() == 1
    n = Notification.objects.get(template="landed_daily_summary")
    assert n.params[1:4] == ["₦50,000", "₦5,000", "₦45,000"]
    b.daily_summary = False
    b.save()
    assert rec.send_daily_summaries() == 0
