from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.schemas.common import utc_iso

Method = Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]
# Headers the client controls; letting a monitor set them breaks the request.
FORBIDDEN_HEADERS = {"host", "content-length", "connection", "transfer-encoding"}
MAX_ROUTE_CHANNELS = 50


def _check_route_ids(value: list[int] | None) -> list[int] | None:
    """Deduplicate, keep order, and bound the list.

    ``None`` means "no dedicated rule" and is preserved; ``[]`` means
    "suppress this event" and is preserved too. Only positive ids are valid.
    """
    if value is None:
        return None
    if len(value) > MAX_ROUTE_CHANNELS:
        raise ValueError(f"at most {MAX_ROUTE_CHANNELS} channels per event")
    seen: list[int] = []
    for channel_id in value:
        if not isinstance(channel_id, int) or channel_id < 1:
            raise ValueError("channel ids must be positive integers")
        if channel_id not in seen:
            seen.append(channel_id)
    return seen


def _check_headers(value: dict[str, str]) -> dict[str, str]:
    if len(value) > 10:
        raise ValueError("at most 10 custom headers")
    for name, header in value.items():
        if name.lower() in FORBIDDEN_HEADERS:
            raise ValueError(f"{name} header cannot be set by a monitor")
        if len(name) > 64 or len(str(header)) > 1024:
            raise ValueError(f"{name} header is too long")
    return {str(k): str(v) for k, v in value.items()}


class MonitorCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=80)
    url: str = Field(max_length=2048)
    method: Method = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    interval_seconds: int = Field(default=60, ge=10, le=86_400)
    timeout_seconds: int = Field(default=10, ge=1, le=60)
    expected_status: int = Field(default=200, ge=100, le=599)
    failure_threshold: int | None = Field(default=None, ge=1, le=10)
    degraded_ms: int | None = Field(default=None, ge=50, le=60_000)
    enabled: bool = True
    notify_down_channel_ids: list[int] | None = None
    notify_recovered_channel_ids: list[int] | None = None

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str]) -> dict[str, str]:
        return _check_headers(value)

    @field_validator("notify_down_channel_ids", "notify_recovered_channel_ids")
    @classmethod
    def _routing(cls, value: list[int] | None) -> list[int] | None:
        return _check_route_ids(value)


class MonitorUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=80)
    url: str | None = Field(default=None, max_length=2048)
    method: Method | None = None
    headers: dict[str, str] | None = None
    interval_seconds: int | None = Field(default=None, ge=10, le=86_400)
    timeout_seconds: int | None = Field(default=None, ge=1, le=60)
    expected_status: int | None = Field(default=None, ge=100, le=599)
    failure_threshold: int | None = Field(default=None, ge=1, le=10)
    degraded_ms: int | None = Field(default=None, ge=50, le=60_000)
    enabled: bool | None = None
    # Unlike the other optional fields, an explicit ``null`` here is meaningful:
    # it resets the event to the account default rule. The route applies these
    # two unconditionally rather than through the "skip None" loop.
    notify_down_channel_ids: list[int] | None = None
    notify_recovered_channel_ids: list[int] | None = None

    @field_validator("headers")
    @classmethod
    def _headers(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return _check_headers(value) if value is not None else None

    @field_validator("notify_down_channel_ids", "notify_recovered_channel_ids")
    @classmethod
    def _routing(cls, value: list[int] | None) -> list[int] | None:
        return _check_route_ids(value)


class MonitorOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    url: str
    method: str
    headers: dict[str, Any]
    interval_seconds: int
    timeout_seconds: int
    expected_status: int
    failure_threshold: int
    degraded_ms: int
    enabled: bool
    status: str
    consecutive_failures: int
    last_checked_at: datetime | None
    next_check_at: datetime | None
    last_response_ms: int | None
    last_error: str | None
    # The raw configuration; ``None`` means "use the account default".
    notify_down_channel_ids: list[int] | None = None
    notify_recovered_channel_ids: list[int] | None = None
    created_at: datetime

    # Filled in by the route from the checks table.
    uptime_24h: float | None = None
    sparkline: list[int | None] = []
    open_incident_id: int | None = None

    @field_serializer("last_checked_at", "next_check_at", "created_at")
    def _as_utc(self, value: datetime | None) -> str | None:
        return utc_iso(value)

    @field_validator(
        "notify_down_channel_ids", "notify_recovered_channel_ids", mode="before"
    )
    @classmethod
    def _tolerate_corrupt_stored_rule(cls, value: Any) -> list[int] | None:
        """A hand-edited or corrupt column must not break the whole monitor.

        Only a list of ints is a valid stored rule; anything else is reported
        as ``None`` so the response still renders. Delivery itself fails
        closed — see ``notifications.resolve_route``.
        """
        if value is None:
            return None
        if isinstance(value, list) and all(
            isinstance(item, int) and not isinstance(item, bool) and item >= 1
            for item in value
        ):
            return value
        return None


class MonitorDetail(MonitorOut):
    uptime: dict[str, Any] = {}
    response_series: list[dict[str, Any]] = []
    avg_response_ms: int | None = None
    # The effective rule for each event, computed from the current channel
    # state — this is what a "Run check now" would use right now.
    routing: dict[str, Any] = {}
