"""Pause a day from the app.

Customer (JWT; view-as tokens are read-only, so admins can't pause for someone):
  GET  /v2/me/pauses?month=YYYY-MM   requests in flight + days paused from the app, cutoff
  POST /v2/me/pauses {dog, date, action: "pause" | "resume"}

Sheet (HMAC-signed like the schedule sync; Apps Script polls every few minutes):
  POST /v2/schedule/pauses/pending   pending requests to write into the month tab
  POST /v2/schedule/pauses/ack       {results: [{id, result: "applied" | "rejected", note}]}

Rules
- Only future days, and only until PAUSE_CUTOFF_HOUR (IST) the evening before.
- Pause: the day must be a meal in the sheet. The dish is kept on the request so Undo can
  put it back. Undo of a pause the kitchen typed is refused: the app doesn't know the dish.
- A pause and its undo before the sheet picks them up cancel each other out.
- The sheet is the source of truth: after Apps Script writes the cell, the normal sync
  turns it into a PAUSE (credit) day, and billing follows.
"""
from datetime import date as Date, datetime, time, timedelta, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.config import settings
from app.database import get_db
from app.models.user import User
from app.models.v2 import Delivery, Dog, PauseRequest
from app.routers.v2_schedule import IST, name_key, verified_body

router = APIRouter(tags=["v2 pause"])


def now_ist() -> datetime:
    return datetime.now(IST)


def cutoff_for(day: Date) -> datetime:
    """Last moment the customer can change `day`: PAUSE_CUTOFF_HOUR on the day before."""
    return datetime.combine(day - timedelta(days=1), time(settings.PAUSE_CUTOFF_HOUR, 0), IST)


def is_paused(d: Delivery) -> bool:
    return d.kind == "keyword" and (d.keyword or "").upper() == "PAUSE"


async def last_app_pause(db: AsyncSession, dog_id: int, day: Date) -> Optional[PauseRequest]:
    """The pause the app applied for this day, if it is still in force (no undo applied after it)."""
    rows = (await db.execute(select(PauseRequest).where(
        PauseRequest.dog_id == dog_id, PauseRequest.delivery_date == day, PauseRequest.status == "applied")
        .order_by(PauseRequest.applied_at.desc(), PauseRequest.id.desc()).limit(1))).scalars().all()
    return rows[0] if rows and rows[0].action == "pause" else None


# ---------- customer ----------

@router.get("/v2/me/pauses")
async def my_pauses(month: str = Query(..., pattern=r"^\d{4}-\d{2}$"),
                    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    y, m = map(int, month.split("-"))
    first = Date(y, m, 1)
    last = Date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    rows = (await db.execute(
        select(PauseRequest, Dog.name).join(Dog, Dog.id == PauseRequest.dog_id)
        .where(PauseRequest.user_id == user.id, PauseRequest.delivery_date.between(first, last),
               PauseRequest.status.in_(("pending", "applied", "rejected")))
        .order_by(PauseRequest.id))).all()
    pending, latest_applied, rejected = [], {}, []
    for r, dog in rows:
        key = (dog, r.delivery_date.isoformat())
        if r.status == "pending":
            pending.append({"dog": dog, "date": key[1], "action": r.action})
        elif r.status == "applied":
            latest_applied[key] = r.action
        elif r.status == "rejected" and r.delivery_date >= now_ist().date():
            rejected.append({"dog": dog, "date": key[1], "action": r.action, "note": r.note})
    return {
        "cutoff_hour": settings.PAUSE_CUTOFF_HOUR,
        "now": now_ist().isoformat(timespec="minutes"),
        "pending": pending,
        "app_paused": [{"dog": d, "date": day} for (d, day), a in latest_applied.items() if a == "pause"],
        "rejected": rejected,
    }


class PauseIn(BaseModel):
    dog: str = Field(min_length=1, max_length=120)
    date: Date
    action: Literal["pause", "resume"]


@router.post("/v2/me/pauses")
async def request_pause(p: PauseIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    dogs = (await db.execute(select(Dog).where(Dog.user_id == user.id, Dog.active.is_(True)))).scalars().all()
    dog = next((d for d in dogs if name_key(d.name) == name_key(p.dog)), None)
    if dog is None:
        raise HTTPException(404, "We couldn't find that dog on your account.")
    label = p.date.strftime("%-d %b")
    if now_ist() >= cutoff_for(p.date):
        hour = time(settings.PAUSE_CUTOFF_HOUR).strftime("%-I %p").lower()
        raise HTTPException(409, f"Changes for {label} closed at {hour} the day before. Please message the kitchen.")

    d = (await db.execute(select(Delivery).where(
        Delivery.dog_id == dog.id, Delivery.delivery_date == p.date).with_for_update())).scalar_one_or_none()
    if d is None:
        raise HTTPException(409, f"There's no delivery planned for {dog.name} on {label}.")

    open_req = (await db.execute(select(PauseRequest).where(
        PauseRequest.dog_id == dog.id, PauseRequest.delivery_date == p.date,
        PauseRequest.status == "pending").with_for_update())).scalar_one_or_none()
    if open_req is not None:
        if open_req.action == p.action:
            return {"dog": dog.name, "date": p.date.isoformat(), "state": f"{p.action}_requested"}
        open_req.status, open_req.note = "cancelled", "undone in the app before the sheet picked it up"
        await db.commit()
        return {"dog": dog.name, "date": p.date.isoformat(), "state": "cancelled"}

    if p.action == "pause":
        if is_paused(d):
            raise HTTPException(409, f"{dog.name} is already paused on {label}.")
        if d.kind != "meal":
            raise HTTPException(409, f"There's no meal to pause for {dog.name} on {label}.")
        original = d.raw_value
    else:
        if not is_paused(d):
            raise HTTPException(409, f"{dog.name} isn't paused on {label}.")
        app_pause = await last_app_pause(db, dog.id, p.date)
        if app_pause is None or not app_pause.original_value:
            raise HTTPException(409, "The kitchen paused this day. Please message them to change it.")
        original = app_pause.original_value

    db.add(PauseRequest(user_id=user.id, dog_id=dog.id, delivery_date=p.date, action=p.action,
                        original_value=original))
    await db.commit()
    return {"dog": dog.name, "date": p.date.isoformat(), "state": f"{p.action}_requested"}


# ---------- sheet (Apps Script) ----------

@router.post("/v2/schedule/pauses/pending")
async def pending_for_sheet(request: Request, db: AsyncSession = Depends(get_db)):
    await verified_body(request)
    now = now_ist()
    rows = (await db.execute(
        select(PauseRequest, Dog, User).join(Dog, Dog.id == PauseRequest.dog_id).join(User, User.id == PauseRequest.user_id)
        .where(PauseRequest.status == "pending").order_by(PauseRequest.id).with_for_update(of=PauseRequest))).all()
    out = []
    for r, dog, u in rows:
        # Missed its cutoff (script was off): too late to change the kitchen's plan.
        if now >= cutoff_for(r.delivery_date) + timedelta(minutes=30):
            r.status, r.note = "expired", "not picked up before the cutoff"
            continue
        # The sheet tab only knows the owner's number and the dog's name.
        out.append({"id": r.id, "action": r.action, "date": r.delivery_date.isoformat(),
                    "phone": u.wa_phone, "owner": u.name, "dog": dog.name,
                    "original_value": r.original_value,
                    "requested_at": r.created_at.astimezone(IST).isoformat(timespec="minutes") if r.created_at else None})
    await db.commit()
    return {"requests": out}


class AckItem(BaseModel):
    id: int
    result: Literal["applied", "rejected"]
    note: str = Field("", max_length=500)


class AckIn(BaseModel):
    results: list[AckItem] = Field(max_length=500)


@router.post("/v2/schedule/pauses/ack")
async def ack_from_sheet(request: Request, db: AsyncSession = Depends(get_db)):
    p = AckIn.model_validate_json(await verified_body(request))
    done = 0
    for a in p.results:
        r = await db.get(PauseRequest, a.id, with_for_update=True)
        if r is None or r.status != "pending":
            continue
        r.status, r.note = a.result, a.note or None
        r.applied_at = datetime.now(timezone.utc) if a.result == "applied" else None
        done += 1
    await db.commit()
    return {"updated": done}
