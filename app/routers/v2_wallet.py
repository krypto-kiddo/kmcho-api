"""v2 customer wallet: one month of money, day by day.

GET /v2/me/wallet?month=YYYY-MM   (default: this IST month)

Only once the customer's opening balance is applied (app/v2_opening.py); before that
{"money": false}. Months before the opening month are not offered: v1 history stays in v1.

Each day lists, per dog, what the sheet did with money: a meal charged, a pause kept as
credit, a kitchen holiday not charged. Ledger rows that are not v2 meal charges (payments,
the opening balance, anything an admin adds in v1) appear on their own day as well.
opening = balance at 00:00 IST on the 1st, worked back from the stored balance through the
completed ledger rows, so it always agrees with v1 statements.
"""
from collections import defaultdict
from datetime import date as Date, datetime, time, timedelta
from decimal import Decimal
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.database import get_db
from app.models.ledger import Ledger
from app.models.user import User
from app.models.v2 import Delivery, Dog, OpeningBalance
from app.v2_billing import IST, month_of, today_ist
from app.v2_topay import to_pay

router = APIRouter(tags=["v2 me"])

PLUS = ("credit", "refund")  # everything else completed counts as minus


def signed(row: Ledger) -> Decimal:
    a = Decimal(row.amount)
    return a if row.type in PLUS else -a


def money(x: Optional[Decimal]) -> Optional[str]:
    return None if x is None else str(Decimal(x).quantize(Decimal("0.01")))


def month_start(month: str) -> datetime:
    y, m = map(int, month.split("-"))
    return datetime.combine(Date(y, m, 1), time(0, 0), IST)


def add_month(month: str, n: int) -> str:
    y, m = map(int, month.split("-"))
    i = y * 12 + m - 1 + n
    return f"{i // 12}-{i % 12 + 1:02d}"


@router.get("/v2/me/wallet")
async def wallet(month: Optional[str] = Query(None, pattern=r"^\d{4}-\d{2}$"),
                 db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    opening_row = (await db.execute(select(OpeningBalance).where(
        OpeningBalance.user_id == user.id, OpeningBalance.applied_at.is_not(None)))).scalar_one_or_none()
    if opening_row is None:
        return {"money": False}

    today = today_ist()
    this_month = today.strftime("%Y-%m")
    first_month = opening_row.month
    month = month or this_month
    if month < first_month or month > this_month:
        raise HTTPException(status_code=404, detail="No statement for that month.")
    months = []
    m = first_month
    while m <= this_month:
        months.append(m)
        m = add_month(m, 1)

    start, end = month_start(month), month_start(add_month(month, 1))
    _, first, last = month_of(start.date())
    upto = min(last, today)

    # Balance at the start: stored balance minus every completed entry from then on.
    later = (await db.execute(select(Ledger).where(
        Ledger.user_id == user.id, Ledger.status == "completed", Ledger.created_at >= start))).scalars().all()
    opening = Decimal(user.current_balance) - sum((signed(r) for r in later), Decimal("0"))
    in_month = [r for r in later if r.created_at < end]
    closing = opening + sum((signed(r) for r in in_month), Decimal("0"))

    # Sheet days with a money outcome, up to today.
    rows = (await db.execute(
        select(Delivery, Dog).join(Dog, Dog.id == Delivery.dog_id)
        .where(Dog.user_id == user.id, Delivery.delivery_date.between(first, upto),
               or_(Delivery.billed_at.is_not(None), Delivery.billing == "skip"))
        .order_by(Delivery.delivery_date, Dog.name))).all()
    meal_ledger_ids = {d.billed_ledger_id for d, _ in rows if d.billed_ledger_id}

    days: dict[str, list[dict]] = defaultdict(list)
    meals = paused = 0
    charged = kept = Decimal("0")
    for d, dog in rows:
        what = d.dish or (d.reason or "").strip() or (d.keyword or "").title() or d.raw_value
        if d.billing == "charge" and d.billed_at:
            meals += 1
            charged += Decimal(d.amount or 0)
            days[d.delivery_date.isoformat()].append(
                {"kind": "meal", "dog": dog.name, "text": what, "amount": money(-Decimal(d.amount or 0))})
        elif d.billing == "credit" and d.billed_at:
            paused += 1
            kept += Decimal(d.amount or 0)
            days[d.delivery_date.isoformat()].append(
                {"kind": "pause", "dog": dog.name, "text": what, "amount": None, "kept": money(d.amount)})
        elif d.billing == "skip":
            days[d.delivery_date.isoformat()].append(
                {"kind": "holiday", "dog": dog.name, "text": what, "amount": None})

    paid = other = Decimal("0")
    for r in in_month:
        if r.id in meal_ledger_ids:
            continue
        day = r.created_at.astimezone(IST).date()
        kind = ("opening" if r.created_at == start - timedelta(seconds=1) or r.mode_of_payment == "opening"
                else "payment" if r.type == "credit" else "adjustment")
        if kind == "payment":
            paid += Decimal(r.amount)
        elif kind == "adjustment":
            other += signed(r)
        days[day.isoformat()].append({
            "kind": kind, "dog": None, "text": r.description or ("Payment received" if kind == "payment" else "Adjustment"),
            "amount": money(signed(r)), "mode": r.mode_of_payment if kind == "payment" else None})

    return {
        "money": True,
        "name": user.name,
        "month": month,
        "months": months,
        "today": today.isoformat(),
        "opening": money(opening),
        "closing": money(closing),
        "balance": money(Decimal(user.current_balance)),
        "to_pay": await to_pay(db, user, today) if month == this_month else None,
        "totals": {"meals": meals, "charged": money(charged), "paused": paused, "kept_as_credit": money(kept),
                   "paid": money(paid), "other": money(other)},
        "days": [{"date": k, "items": v} for k, v in sorted(days.items(), reverse=True)],
    }
