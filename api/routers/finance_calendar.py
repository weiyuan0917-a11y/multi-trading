from typing import Literal

from fastapi import APIRouter

from api.services.finance_calendar import get_calendar

router = APIRouter(prefix="/market", tags=["finance-calendar"])


@router.get("/finance-calendar")
def finance_calendar(window: Literal["48h", "7d"] = "48h", scope: Literal["us", "global"] = "us"):
    hours = 168 if window == "7d" else 48
    return get_calendar(hours, include_all=True) if scope == "global" else get_calendar(hours)
