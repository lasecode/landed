"""The AI assistant, with a scripted fake model (no real API calls)."""
import json

import pytest
from django.test import Client

from accounts.models import Business, User
from assistant import agent, llm
from assistant.models import Action, Turn
from messaging.models import Notification
from payments.services.invoicing import create_invoice, find_or_create_customer
from records.models import Expense, Product, Sale

pytestmark = pytest.mark.django_db


class FakeLLM:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def create(self, *, system, messages, tools, max_tokens=900):
        self.calls.append({"system": system, "messages": json.loads(json.dumps(messages)), "tools": tools})
        return self.responses.pop(0)


def tool(name, **inp):
    return {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": f"t_{name}", "name": name, "input": inp}]}


def say(text):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}


@pytest.fixture
def pro(seller, settings):
    settings.ANTHROPIC_API_KEY = "test-key"
    b, u = seller
    b.plan = Business.Plan.PRO
    b.save()
    return b, u


def wa(phone, text):
    body = {"entry": [{"changes": [{"value": {"messages": [{"from": phone, "type": "text", "text": {"body": text}}]}}]}]}
    return Client().post("/webhooks/whatsapp/", data=json.dumps(body), content_type="application/json")


def last_reply():
    return Notification.objects.filter(template="text").order_by("-id").first().params[0]


def test_records_a_sale_from_pidgin(pro):
    b, u = pro
    Product.objects.create(business=b, name="Rice", price=4_500_000, stock=10)
    fake = FakeLLM(tool("record_sale", item="rice", product_name="Rice", quantity=2, amount=90000, channel="cash",
                        customer_name="Iya Bisi"),
                   say("✅ Recorded: 2 × Rice, *₦90,000* cash to Iya Bisi. Rice left: 8. Reply *undo* to remove it."))
    llm.set_client(fake)
    wa(u.phone, "I don sell two bag of rice for Iya Bisi, 90k, she pay cash")
    s = Sale.objects.get()
    assert s.amount == 9_000_000 and s.quantity == 2 and s.customer.name == "Iya Bisi" and s.source == "ai"
    assert Product.objects.get().stock == 8
    assert "Recorded" in last_reply()
    assert Action.objects.get().status == Action.Status.DONE
    assert Turn.objects.count() == 2
    # the tool result went back to the model
    assert "Recorded sale" in fake.calls[1]["messages"][-1]["content"][0]["content"]
    assert "Iya Bisi" not in fake.calls[0]["system"]  # system prompt is business context, not chat


def test_bulk_reminder_waits_for_yes(pro):
    b, u = pro
    for name, phone in [("Ada", "08031110001"), ("Musa", "08031110002")]:
        create_invoice(b, amount=500_000, customer=find_or_create_customer(b, name, phone), send=False)
    llm.set_client(FakeLLM(tool("remind_all_debtors"),
                           say("This will remind Ada and Musa. Reply *YES* to send or *NO* to cancel.")))
    wa(u.phone, "remind everybody wey owe me")
    a = Action.objects.get()
    assert a.status == Action.Status.PENDING
    assert Notification.objects.filter(template="landed_reminder").count() == 0
    wa(u.phone, "yes")
    a.refresh_from_db()
    assert a.status == Action.Status.APPROVED
    assert Notification.objects.filter(template="landed_reminder").count() == 2
    assert "Sent reminders to 2 customers" in last_reply()


def test_no_declines(pro):
    b, u = pro
    Product.objects.create(business=b, name="Rice", price=4_500_000)
    llm.set_client(FakeLLM(tool("update_price", product_name="Rice", price=48000), say("Reply YES or NO.")))
    wa(u.phone, "rice is now 48k")
    wa(u.phone, "no")
    assert Action.objects.get().status == Action.Status.DECLINED
    assert Product.objects.get().price == 4_500_000


def test_staff_cannot_use_owner_tools(pro):
    b, u = pro
    staff = User.objects.create_user("08030000044", None, name="Emeka", business=b, role=User.Role.STAFF)
    fake = FakeLLM(tool("update_settings", fees_paid_by="customer"), say("Only the owner can change that."))
    llm.set_client(fake)
    wa(staff.phone, "make customers pay the fees")
    assert "only the business owner" in fake.calls[1]["messages"][-1]["content"][0]["content"].lower()
    b.refresh_from_db()
    assert b.fees_paid_by == "seller" and not Action.objects.exists()


def test_check_payment_says_no_when_nothing_landed(pro):
    b, u = pro
    fake = FakeLLM(tool("check_payment", customer_name="Kunle", amount=45000), say("No, nothing from Kunle."))
    llm.set_client(fake)
    wa(u.phone, "Kunle say he don send 45k, abeg check")
    assert fake.calls[1]["messages"][-1]["content"][0]["content"].startswith("NO payment")


def test_menu_words_and_numbers_stay_on_the_menu(pro):
    b, u = pro
    fake = FakeLLM()
    llm.set_client(fake)
    wa(u.phone, "menu")
    assert "Reply with a number" in last_reply()
    wa(u.phone, "3")  # mid-flow now: the next free text belongs to the menu too
    wa(u.phone, "5k fuel")
    assert Expense.objects.get().amount == 500_000
    assert fake.calls == []


def test_free_plan_never_calls_the_ai(seller, settings):
    settings.ANTHROPIC_API_KEY = "test-key"
    b, u = seller
    fake = FakeLLM()
    llm.set_client(fake)
    wa(u.phone, "how much did I make this week")
    assert fake.calls == [] and "Reply with a number" in last_reply()


def test_ai_failure_falls_back_to_menu(pro):
    b, u = pro

    class Broken:
        def create(self, **kw):
            raise llm.LLMError("503")

    llm.set_client(Broken())
    wa(u.phone, "how far")
    assert "Reply with a number" in last_reply()


def test_history_is_sent_back(pro):
    b, u = pro
    fake = FakeLLM(say("Hello!"), say("Still here."))
    llm.set_client(fake)
    wa(u.phone, "how far")
    wa(u.phone, "you there?")
    msgs = fake.calls[1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"] and msgs[0]["content"] == "how far"


def test_send_invoice_needs_approval_then_sends(pro):
    b, u = pro
    llm.set_client(FakeLLM(tool("create_invoice", customer_name="Funmi", amount=35000, description="jollof tray",
                                phone="08035550123", send=True), say("Reply YES to send.")))
    wa(u.phone, "send Funmi invoice 35k for jollof tray, her number na 08035550123")
    assert Action.objects.get().status == Action.Status.PENDING
    wa(u.phone, "yes")
    assert Notification.objects.filter(template="landed_invoice", to="2348035550123").exists()


def test_web_records_and_ai_log(owner_client, seller):
    b, u = seller
    assert owner_client.get("/app/records/").status_code == 200
    owner_client.post("/app/records/sale/", {"amount": "15000", "channel": "pos", "description": "shoes"})
    owner_client.post("/app/records/expense/", {"amount": "2000", "note": "fuel"})
    owner_client.post("/app/products/save/", {"name": "Garri", "price": "3000", "stock": "12"})
    assert Sale.objects.get().amount == 1_500_000 and Expense.objects.get().category == "fuel"
    assert Product.objects.get().stock == 12
    for tab in ("sales", "expenses", "products"):
        assert owner_client.get(f"/app/records/?tab={tab}").status_code == 200
    a = Action.objects.create(business=b, user=u, tool="update_settings", args={"due_days": 10},
                              summary="Change settings", status=Action.Status.PENDING)
    assert b"Waiting for your approval" in owner_client.get("/app/assistant/").content
    owner_client.post(f"/app/assistant/{a.pk}/approve/")
    b.refresh_from_db()
    assert b.due_days == 10
