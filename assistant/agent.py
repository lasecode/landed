"""Landed's AI business assistant: reads the seller's message, uses tools, replies on WhatsApp.

It works under the "Manager" setting: routine work (recording, look-ups, single reminders) happens straight away
and can be undone; money, bulk messages, prices, settings and cancelling wait for the owner's yes.
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from payments.money import naira

from . import llm
from .models import Action, Turn
from .tools import BY_NAME, TOOLS, Ctx, ToolError, needs_confirmation

log = logging.getLogger("landed.assistant")
HISTORY_TURNS = 12
HISTORY_HOURS = 24
PENDING_MINUTES = 30
MAX_STEPS = 6
YES = {"yes", "y", "yeah", "yep", "ok", "okay", "confirm", "go ahead", "do it", "sure", "approve", "send", "send it",
       "1", "yes please", "abeg do am", "do am", "oya"}
NO = {"no", "n", "nope", "cancel", "stop", "don't", "dont", "2", "no thanks", "leave it"}
MAX_REPLY = 3500


def enabled_for(business) -> bool:
    if not settings.ANTHROPIC_API_KEY:
        return False
    return business.plan == business.Plan.PRO or settings.ASSISTANT_FOR_ALL


def _system(user) -> str:
    from records.models import Product

    b = user.business
    now = timezone.localtime()
    prods = list(Product.objects.filter(business=b, active=True).order_by("name")[:30])
    plist = "; ".join(f"{p.name}" + (f" {naira(p.price)}" if p.price else "") + (f" ({p.stock} in stock)" if p.tracks_stock else "")
                      for p in prods) or "none saved yet"
    role = "the owner" if user.is_owner else "a staff member (can't see profit or change settings)"
    return f"""You are Landed, the AI business assistant for "{b.name}", a small business in Nigeria, working inside WhatsApp.
You are talking to {user.name or 'the seller'}, {role}. It is {now:%A %d %B %Y, %H:%M} in Lagos.

Your job is to run the business admin for them: record sales, expenses and stock; keep track of who owes; send invoices
and reminders; and answer questions about their money. Always use the tools for facts and actions. Never make up
numbers, names or results.

How to write:
- Short WhatsApp messages: a few lines, under 600 characters unless you are listing. No headings, tables or markdown
  except *bold* for key numbers. Money like ₦45,000.
- Plain, warm English. If they write in Pidgin, you may answer in simple Pidgin.
- After recording something, say what you recorded in one line and that they can reply *undo*.

Rules:
- Amounts: "45k" = 45000, "1.2m" = 1200000, "5h" or "500" = 500. Tool amounts are in naira.
- If a message could mean different things (e.g. "Ada 20k" could be a sale, a debt, a payment or an invoice), ask one
  short question with numbered choices instead of guessing.
- "Did X pay?" or a transfer screenshot: use check_payment. Only payments Landed confirms are real.
- Payments through a Landed pay link record themselves; never record them again as sales.
- Some tools need the owner's approval. When a tool says it is waiting for approval, tell them exactly what will
  happen and ask them to reply YES or NO.
- You cannot move money, change the bank account payouts go to, delete old records, or message anyone who isn't
  already one of their customers. If asked, say so kindly; for bank details they can reply *web* for a login link.
- Never ask for or accept PINs, OTPs, BVNs, card numbers or passwords.
- They can reply *menu* at any time for the numbered menu.

Fees: {"customers pay the fees" if b.fees_paid_by == "customer" else "the seller pays the fees"}.
Saved products: {plist}."""


def _history(user) -> list:
    since = timezone.now() - timedelta(hours=HISTORY_HOURS)
    turns = list(Turn.objects.filter(business=user.business, user=user, created_at__gte=since)
                 .order_by("-created_at")[:HISTORY_TURNS])[::-1]
    msgs = [{"role": t.role, "content": t.text} for t in turns]
    while msgs and msgs[0]["role"] != "user":  # the API wants to start with the user
        msgs.pop(0)
    return msgs


def _pending(user) -> Action | None:
    cutoff = timezone.now() - timedelta(minutes=PENDING_MINUTES)
    Action.objects.filter(business=user.business, user=user, status=Action.Status.PENDING,
                          created_at__lt=cutoff).update(status=Action.Status.EXPIRED)
    return Action.objects.filter(business=user.business, user=user, status=Action.Status.PENDING).first()


def _run(tool, ctx: Ctx, args: dict) -> str:
    try:
        with transaction.atomic():
            return tool.fn(ctx, **args)
    except ToolError as e:
        return f"Couldn't do it: {e}"
    except TypeError as e:
        log.warning("tool %s bad args %s: %s", tool.name, args, e)
        return "Couldn't do it: some details were missing or wrong."


def approve(action: Action, user) -> str:
    tool = BY_NAME.get(action.tool)
    if tool is None or action.status != Action.Status.PENDING:
        return "That request is no longer waiting."
    if tool.owner_only and not user.is_owner:
        return "Only the business owner can approve that."
    result = _run(tool, Ctx(user), action.args)
    action.status = Action.Status.FAILED if result.startswith("Couldn't") else Action.Status.APPROVED
    action.result = result
    action.save(update_fields=["status", "result"])
    return result


def decline(action: Action) -> str:
    action.status = Action.Status.DECLINED
    action.save(update_fields=["status"])
    return "Okay, I won't do that."


def _call_tool(name: str, args: dict, ctx: Ctx) -> str:
    tool = BY_NAME.get(name)
    if tool is None:
        return "Unknown tool."
    if tool.owner_only and not ctx.owner:
        return "Not allowed: only the business owner can do this. Tell the staff member to ask the owner."
    summary = (tool.describe(args) if tool.describe else name)[:300]
    if needs_confirmation(tool, args):
        if not ctx.owner:
            return "Not allowed: this needs the owner's approval. Tell the staff member to ask the owner."
        Action.objects.filter(business=ctx.business, user=ctx.user, status=Action.Status.PENDING) \
            .update(status=Action.Status.EXPIRED)
        Action.objects.create(business=ctx.business, user=ctx.user, tool=name, args=args, summary=summary,
                              status=Action.Status.PENDING)
        return (f"NOT DONE YET. Waiting for the owner's approval: {summary}. Ask them to reply YES to go ahead or NO "
                "to cancel.")
    result = _run(tool, ctx, args)
    if tool.kind != "read":
        Action.objects.create(business=ctx.business, user=ctx.user, tool=name, args=args, summary=summary,
                              result=result[:2000],
                              status=Action.Status.FAILED if result.startswith("Couldn't") else Action.Status.DONE)
    return result


def handle(user, text: str) -> str:
    ctx = Ctx(user)
    low = text.strip().lower().rstrip("!.")
    pending = _pending(user)
    if pending and (low in YES or low in NO):
        reply = approve(pending, user) if low in YES else decline(pending)
        reply = ("✅ " + reply) if not reply.startswith(("Couldn't", "Okay")) else reply
        Turn.objects.create(business=user.business, user=user, role=Turn.Role.USER, text=text)
        Turn.objects.create(business=user.business, user=user, role=Turn.Role.ASSISTANT, text=reply)
        return reply

    messages = _history(user) + [{"role": "user", "content": text}]
    system = _system(user)
    schemas = [t.schema() for t in TOOLS]
    client = llm.get_client()
    reply = ""
    for _ in range(MAX_STEPS):
        resp = client.create(system=system, messages=messages, tools=schemas)
        content = resp.get("content", [])
        messages.append({"role": "assistant", "content": content})
        uses = [c for c in content if c.get("type") == "tool_use"]
        texts = [c.get("text", "") for c in content if c.get("type") == "text"]
        if resp.get("stop_reason") != "tool_use" or not uses:
            reply = "\n".join(t for t in texts if t).strip()
            break
        results = []
        for u in uses:
            out = _call_tool(u["name"], u.get("input") or {}, ctx)
            log.info("tool %s %s -> %s", u["name"], json.dumps(u.get("input"))[:200], out[:200])
            results.append({"type": "tool_result", "tool_use_id": u["id"], "content": out[:4000]})
        messages.append({"role": "user", "content": results})
    if not reply:
        reply = "Sorry, I couldn't finish that. Try again, or reply *menu* for the menu."
    reply = reply[:MAX_REPLY]
    Turn.objects.create(business=user.business, user=user, role=Turn.Role.USER, text=text)
    Turn.objects.create(business=user.business, user=user, role=Turn.Role.ASSISTANT, text=reply)
    return reply
