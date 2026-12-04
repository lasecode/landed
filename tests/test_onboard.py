"""Signing up for Landed entirely on WhatsApp."""
import pytest

from accounts.models import Business, User
from messaging import onboard
from messaging.views import handle_inbound

pytestmark = pytest.mark.django_db
P = "2348061110000"


def say(text):
    return handle_inbound(P, text)


def test_full_signup_on_whatsapp(monkeypatch):
    from django.test import Client

    assert "Reply *join*" in say("what is this?")
    assert "What's your business called?" in say("Hi")
    assert "And what's your name?" in say("Adaeze Foods")
    r = say("Adaeze Okafor")
    assert "Which bank" in r and "3. Moniepoint" in r
    assert "10-digit account number" in say("3")
    assert "10 digits" in say("12345")
    r = say("8012 345 678")
    assert "Is this you?" in r and "••5678" in r
    assert "I agree" in say("1")
    r = say("1")
    assert "You're in, Adaeze Foods" in r and "Moniepoint" in r
    b = Business.objects.get()
    u = User.objects.get(phone=P)
    assert b.can_receive_payments and u.is_owner and not u.has_usable_password()
    # now a seller: the normal menu answers, and "web" gives a one-tap login link
    r = say("web")
    link = r.split("\n\n")[1].split("\n")[0].strip()
    c = Client()
    path = link.split("://", 1)[1].split("/", 1)[1]
    assert c.get("/" + path).status_code == 302 and c.get("/app/").status_code == 200
    assert "already used" in Client().get("/" + path, follow=True).content.decode()  # single use


def test_wrong_name_goes_back_to_bank():
    say("join"); say("Biz"); say("Name"); say("1"); say("8012345678")
    assert "Which bank" in say("2")
    assert not Business.objects.exists()


def test_customer_reply_is_not_a_signup(seller):
    from payments.services.invoicing import find_or_create_customer

    b, _ = seller
    find_or_create_customer(b, "Tunde Bello", "08061110000")
    r = say("thanks, I've paid")
    assert b.name in r and "Reply *join*" in r
    assert say("ok") is None or b.name in say("ok")
    assert not Business.objects.exclude(pk=b.pk).exists()


def test_banks_by_name_and_restart():
    say("join"); say("Biz"); say("Name")
    r = say("wema")
    assert "10-digit" in r and "Wema Bank" in r
    assert "business called" in say("0")


def test_privacy_and_terms_pages(client):
    for url in ("/privacy/", "/terms/"):
        r = client.get(url)
        assert r.status_code == 200
    assert b"delete my account" in client.get("/privacy/").content
