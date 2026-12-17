"""Pydantic models for service inputs and outputs.

Inputs are strict: unknown fields are rejected, datetimes must carry a UTC
offset (naive datetimes are refused), and they are normalised to UTC.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

MAX_DURATION = timedelta(hours=24)
MIN_DURATION = timedelta(minutes=1)
MAX_MEMBERS = 50
MAX_LIST_LIMIT = 100

AppointmentStatus = Literal["scheduled", "cancelled"]


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]


def _check_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown IANA time zone: {name!r}") from exc
    return name


TimeZoneName = Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_check_timezone)]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, frozen=True)


class _TimeWindow(_Input):
    start: UtcDatetime
    end: UtcDatetime

    @model_validator(mode="after")
    def _check_window(self):
        if self.end <= self.start:
            raise ValueError("end must be after start")
        duration = self.end - self.start
        if duration < MIN_DURATION:
            raise ValueError(f"duration must be at least {MIN_DURATION}")
        if duration > MAX_DURATION:
            raise ValueError(f"duration must be at most {MAX_DURATION}")
        return self


class BookAppointmentIn(_TimeWindow):
    organizer_id: UUID
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    timezone: TimeZoneName = "UTC"
    member_ids: list[UUID] = Field(default_factory=list, max_length=MAX_MEMBERS)

    @field_validator("member_ids")
    @classmethod
    def _unique_members(cls, value: list[UUID]) -> list[UUID]:
        if len(set(value)) != len(value):
            raise ValueError("member_ids must not contain duplicates")
        return value

    @model_validator(mode="after")
    def _organizer_not_member(self):
        if self.organizer_id in self.member_ids:
            raise ValueError("the organizer cannot also be listed as a member")
        return self


class CancelAppointmentIn(_Input):
    appointment_id: UUID


class RescheduleBody(_TimeWindow):
    """Reschedule fields other than the appointment id (REST takes the id from the path)."""

    timezone: TimeZoneName | None = None  # keep the current zone when omitted


class RescheduleAppointmentIn(RescheduleBody):
    appointment_id: UUID


class MemberBody(_Input):
    """Member fields other than the appointment id (REST takes the id from the path)."""

    user_id: UUID


class MemberChangeIn(MemberBody):
    appointment_id: UUID


class GetAppointmentIn(_Input):
    appointment_id: UUID


class ListAppointmentsIn(_Input):
    user_id: UUID | None = None            # organizer or member
    status: AppointmentStatus | None = None
    window_start: UtcDatetime | None = None  # overlaps [window_start, window_end)
    window_end: UtcDatetime | None = None
    limit: int = Field(default=50, ge=1, le=MAX_LIST_LIMIT)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def _check_window(self):
        if self.window_start and self.window_end and self.window_end <= self.window_start:
            raise ValueError("window_end must be after window_start")
        return self


class Appointment(BaseModel):
    """An appointment as returned to callers. All timestamps are UTC."""

    model_config = ConfigDict(frozen=True)

    id: UUID
    organizer_id: UUID
    title: str
    description: str | None
    start: UtcDatetime
    end: UtcDatetime
    timezone: str
    status: AppointmentStatus
    member_ids: list[UUID]
    created_at: UtcDatetime
    updated_at: UtcDatetime
    cancelled_at: UtcDatetime | None
