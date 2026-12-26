"""Reading short typed entries like '2 bags rice 90k cash' or '5k fuel'."""
from __future__ import annotations

import re
from dataclasses import dataclass

from payments.money import naira_to_kobo

MONEY_TOKEN = re.compile(r"^₦?\d[\d,]*(?:\.\d+)?[km]?$", re.IGNORECASE)
FILLER = {"i", "don", "done", "have", "sold", "sell", "sale", "sales", "spent", "spend", "paid", "pay", "for",
          "naira", "₦", "n", "of", "the", "a", "to", "on", "at", "just", "today"}
CHANNELS = {
    "cash": "cash", "pos": "pos", "card": "pos", "transfer": "transfer", "trf": "transfer", "tf": "transfer",
    "bank": "transfer", "credit": "credit", "owe": "credit", "owes": "credit", "later": "credit", "debt": "credit",
}


@dataclass
class Entry:
    amount: int | None
    quantity: int
    item: str
    channel: str | None


def _is_amount(tok: str) -> bool:
    return bool(MONEY_TOKEN.match(tok))


def parse_entry(text: str) -> Entry:
    raw = (text or "").replace("₦", " ₦").strip()
    toks = [t.strip(".,;:!") for t in raw.split()]
    toks = [t for t in toks if t]
    channel = None
    keep = []
    for t in toks:
        low = t.lower()
        if low in CHANNELS and channel is None:
            channel = CHANNELS[low]
            continue
        if low in ("pay", "paid") and channel is None:
            continue
        keep.append(t)
    # amount: prefer a token with k/m or a comma, else the largest number that is at least 100
    cands = [(i, t) for i, t in enumerate(keep) if _is_amount(t)]
    amount_i = None
    for i, t in reversed(cands):
        if t.lower().endswith(("k", "m")) or "," in t:
            amount_i = i
            break
    if amount_i is None:
        big = [(i, t) for i, t in cands if float(t.lstrip("₦").replace(",", "") or 0) >= 100]
        if big:
            amount_i = big[-1][0]
    amount = None
    if amount_i is not None:
        try:
            amount = naira_to_kobo(keep[amount_i].lstrip("₦"))
        except ValueError:
            amount = None
        keep.pop(amount_i)
    qty = 1
    if keep and keep[0].isdigit() and int(keep[0]) < 10000 and len(keep) > 1:
        qty = int(keep.pop(0))
    item = " ".join(t for t in keep if t.lower() not in FILLER).strip()
    return Entry(amount, max(qty, 1), item, channel)


def parse_amount(text: str) -> int | None:
    e = parse_entry(text)
    if e.amount is not None:
        return e.amount
    try:
        return naira_to_kobo(text.strip().lstrip("₦"))
    except ValueError:
        return None
