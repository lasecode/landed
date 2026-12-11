import pytest

from accounts.models import Business
from payments.models import Invoice, VirtualAccount
from payments.providers.mock import simulate_transfer
from payments.services import matching
from payments.services.invoicing import create_invoice, find_or_create_customer, pay_account
from payments.services.payouts import gross_up, paystack_fee, seller_share
from payments.tasks import process_webhook  # noqa: F401
from messaging import bot
from messaging.models import Notification

from .conftest import make_seller

pytestmark = pytest.mark.django_db


def test_paystack_fee_matches_real_payments(settings):
    assert paystack_fee(50000) == 750      # ₦500 -> ₦7.50, as Paystack charged
    assert paystack_fee(10000) == 150      # ₦100 -> ₦1.50
    assert paystack_fee(1_000_000) == 25000  # ₦10,000 -> 1.5% + ₦100
    assert paystack_fee(500_000_000) == 200000  # capped at ₦2,000


@pytest.mark.parametrize("net", [10000, 200000, 250000, 4_500_000, 50_000_000])
def test_gross_up_gives_seller_the_full_amount(net):
    b, _ = make_seller()
    gross = gross_up(net, b)
    assert gross % 100 == 0
    assert seller_share(gross, b) >= net
    assert seller_share(gross - 100, b) < net  # smallest whole-naira amount


def _invoice(b, amount=200000):
    c = find_or_create_customer(b, "Ada Obi", "08031112222")
    return create_invoice(b, amount=amount, customer=c, send=False)


def test_seller_pays_by_default():
    b, _ = make_seller()
    inv = _invoice(b)
    acct = pay_account(inv)
    assert acct.amount == 200000 and acct.applies is None and acct.customer_fee == 0


def test_customer_pays_fees_and_invoice_is_paid_exactly():
    b, _ = make_seller()
    b.fees_paid_by = Business.FeesPaidBy.CUSTOMER
    b.save()
    inv = _invoice(b)
    acct = pay_account(inv)
    assert acct.applies == 200000 and acct.amount > 200000
    assert acct.customer_fee == acct.amount - 200000
    from payments.providers import get_provider

    ref = simulate_transfer(acct.account_number, acct.amount, "ADA OBI")
    matching.process(get_provider().verify(ref), "mock")
    inv.refresh_from_db()
    assert inv.status == Invoice.Status.PAID
    assert inv.amount_paid == 200000 and inv.excess_amount == 0


def test_pay_page_shows_exact_amount_warning_and_fee(client):
    b, _ = make_seller()
    b.fees_paid_by = Business.FeesPaidBy.CUSTOMER
    b.save()
    inv = _invoice(b)
    r = client.post(f"/pay/{inv.public_token}/account/")
    html = r.content.decode()
    assert "Send exactly" in html and "payment fees" in html


def test_bot_fee_toggle():
    b, u = make_seller()
    assert "You pay the fees" in bot.handle(u, "fees")
    assert "customers pay the fees" in bot.handle(u, "fees customer")
    b.refresh_from_db()
    assert b.fees_paid_by == "customer"
    bot.handle(u, "fees me")
    b.refresh_from_db()
    assert b.fees_paid_by == "seller"


def test_rejected_transfer_tells_seller_and_customer():
    b, _ = make_seller()
    inv = _invoice(b)
    acct = pay_account(inv)
    out = matching.transfer_rejected(acct.provider_reference, 300000)
    assert "told" in out
    bodies = list(Notification.objects.filter(invoice=inv).values_list("body", flat=True))
    assert any("Paystack is sending it" in t and "₦2,000" in t for t in bodies)
    assert any("send exactly" in t for t in bodies)
    inv.refresh_from_db()
    assert inv.status == Invoice.Status.UNPAID
