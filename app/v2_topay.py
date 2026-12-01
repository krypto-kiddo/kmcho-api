"""What the customer should pay this month (shown on Home and Wallet).

Customers pay a month's plan upfront, so the app shows that, not the running balance:
    to pay = this month's plan (all their dogs) - balance carried in on the 1st - received this month
A balance carried in below zero (dues) adds to it; credit carried in (an advance, paused days)
reduces it. Nothing is shown when the result is zero or less. Meals are still charged day by
day in the ledger (app/v2_billing.py); this is only what the customer is asked to pay.
Due by settings.PAYMENT_DUE_DAY of the month.
"""
from datetime import date as Date, datetime, time
from decimal import Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.ledger import Ledger
from app.models.user import User
from app.models.v2 import Dog, MonthlyAmount
from app.v2_billing import IST, month_of

PLUS = ("credit", "refund")
CENT = Decimal("0.01")


async def to_pay(db: AsyncSession, user: User, today: Date) -> Optional[dict]:
    month, first, last = month_of(today)
    start = datetime.combine(first, time(0, 0), IST)
    plan = Decimal((await db.execute(
        select(func.coalesce(func.sum(MonthlyAmount.amount), 0))
        .join(Dog, Dog.id == MonthlyAmount.dog_id)
        .where(Dog.user_id == user.id, Dog.active.is_(True), MonthlyAmount.month == month))).scalar_one())
    rows = (await db.execute(select(Ledger.type, Ledger.amount).where(
        Ledger.user_id == user.id, Ledger.status == "completed", Ledger.created_at >= start))).all()
    since = sum((Decimal(a) if t in PLUS else -Decimal(a) for t, a in rows), Decimal("0"))
    carried_in = Decimal(user.current_balance) - since
    paid = sum((Decimal(a) for t, a in rows if t in PLUS), Decimal("0"))
    amount = (plan - carried_in - paid).quantize(CENT)
    if amount <= 0:
        return None
    due = Date(first.year, first.month, min(max(settings.PAYMENT_DUE_DAY, 1), last.day))
    return {"amount": str(amount), "month": month, "due_date": due.isoformat(), "plan": str(plan.quantize(CENT)),
            "carried_in": str(carried_in.quantize(CENT)), "paid": str(paid.quantize(CENT))}
