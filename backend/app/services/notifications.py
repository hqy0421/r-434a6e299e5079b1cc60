"""Alert delivery and routing.

Three channel types behind one function: the incident engine hands over a
transition, this module decides which channels the event goes to, renders it
and posts it. Credentials are decrypted here and nowhere else, and never appear
in a log line or an error message.

Routing is per monitor: a monitor may bind its failure and recovery events to
specific channels (``[ids…]``), suppress one of them (``[]``), or leave the
column ``None`` to use the account's enabled channels, which is the behaviour
every monitor had before routing existed.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.net import UnsafeTargetError, validate_target
from app.core.security import decrypt_secret
from app.db.base import utcnow
from app.models import ChannelType, Incident, Monitor, NotificationChannel
from app.services.http_client import get_client
from app.services.incidents import format_duration

logger = logging.getLogger("pulsewatch.notifications")

TELEGRAM_API = "https://api.telegram.org"

EVENT_DOWN = "down"
EVENT_RECOVERED = "recovered"


@dataclass(slots=True)
class RouteChannel:
    """A channel named in a rule, with why it will or will not be used."""

    id: int
    name: str | None = None
    type: str | None = None
    enabled: bool = False
    reason: str | None = None  # "disabled" | "removed" when not deliverable


@dataclass(slots=True)
class ResolvedRoute:
    """What a monitor's rule means right now, before anything is sent."""

    event: str
    mode: str                      # "inherit" | "custom" | "suppress" | "invalid"
    configured_ids: list[int] | None
    deliverable: list[NotificationChannel] = field(default_factory=list)
    skipped: list[RouteChannel] = field(default_factory=list)

    @property
    def source(self) -> str:
        return "account_default" if self.mode == "inherit" else "monitor"

    @property
    def suppressed(self) -> bool:
        return self.mode == "suppress"

    @property
    def status(self) -> str:
        """The configuration state, for the monitor's routing card."""
        if self.mode == "suppress":
            return "suppressed"
        if self.mode == "invalid":
            return "invalid"
        return "active" if self.deliverable else "no_recipients"

    def as_dict(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "mode": self.mode,
            "source": self.source,
            "configured_channel_ids": self.configured_ids,
            "effective_channels": [
                {"id": c.id, "name": c.name, "type": c.type, "enabled": c.enabled}
                for c in self.deliverable
            ],
            "skipped": [
                {"id": c.id, "name": c.name, "reason": c.reason} for c in self.skipped
            ],
            "suppressed": self.suppressed,
            "status": self.status,
        }


@dataclass(slots=True)
class DispatchOutcome:
    route: ResolvedRoute
    results: list[str] = field(default_factory=list)
    status: str = ""               # "delivered" | "failed" | "suppressed" | "no_recipients" | "invalid_config"


def _configured_ids(monitor: Monitor, recovered: bool) -> Any:
    return (
        monitor.notify_recovered_channel_ids
        if recovered
        else monitor.notify_down_channel_ids
    )


def _account_channels(db: Session, user_id: int) -> list[NotificationChannel]:
    return list(
        db.execute(
            select(NotificationChannel).where(
                NotificationChannel.user_id == user_id,
                NotificationChannel.enabled.is_(True),
            )
        ).scalars().all()
    )


def resolve_route(db: Session, monitor: Monitor, *, recovered: bool) -> ResolvedRoute:
    """Decide which channels an event for this monitor goes to.

    Never raises and never falls back silently: a dedicated rule whose channels
    are all unavailable sends nothing rather than leaking a drill alert into
    the production on-call line.
    """
    event = EVENT_RECOVERED if recovered else EVENT_DOWN
    configured = _configured_ids(monitor, recovered)

    if configured is None:
        return ResolvedRoute(
            event=event,
            mode="inherit",
            configured_ids=None,
            deliverable=_account_channels(db, monitor.user_id),
        )

    if not isinstance(configured, list):
        # A corrupted or hand-edited value must fail closed, not broaden the
        # audience to every channel the account owns.
        logger.error(
            "Monitor %s has an invalid %s routing rule; suppressing the alert",
            monitor.id, event,
        )
        return ResolvedRoute(event=event, mode="invalid", configured_ids=None)

    ids: list[int] = []
    for value in configured:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 1 and value not in ids:
            ids.append(value)

    if not ids:
        # An explicitly empty list is the user's "suppress this event"; a list
        # whose entries are all unusable came from nowhere the API allows and
        # fails closed like any other corrupt rule.
        mode = "suppress" if not configured else "invalid"
        if mode == "invalid":
            logger.error(
                "Monitor %s has an invalid %s routing rule; suppressing the alert",
                monitor.id, event,
            )
        return ResolvedRoute(event=event, mode=mode, configured_ids=[] if mode == "suppress" else None)

    # Scoped to the monitor's own user at resolution time, not only at write
    # time: JSON cannot carry a foreign key, and this is the guarantee that
    # another account's channel is never delivered to.
    owned = {
        channel.id: channel
        for channel in db.execute(
            select(NotificationChannel).where(
                NotificationChannel.user_id == monitor.user_id,
                NotificationChannel.id.in_(ids),
            )
        ).scalars().all()
    }

    route = ResolvedRoute(event=event, mode="custom", configured_ids=ids)
    for channel_id in ids:
        channel = owned.get(channel_id)
        if channel is None:
            # Deleted (or never owned, which looks the same from here by design,
            # so the name of another account's channel can never surface).
            route.skipped.append(RouteChannel(id=channel_id, reason="removed"))
        elif not channel.enabled:
            route.skipped.append(
                RouteChannel(
                    id=channel.id, name=channel.name, type=channel.type,
                    enabled=False, reason="disabled",
                )
            )
        else:
            route.deliverable.append(channel)
    return route


def routing_note(outcome: DispatchOutcome) -> tuple[str, str, dict[str, Any]] | None:
    """A timeline entry confirming the rule that was actually applied.

    Returns ``None`` only for the legacy case — no dedicated rule and no
    enabled account channels — where silence is what the monitor always had.
    """
    route = outcome.route
    if route.mode == "inherit" and route.status == "no_recipients":
        return None

    meta: dict[str, Any] = {
        "event": route.event,
        "source": route.source,
        "mode": route.mode,
        "configured_channel_ids": route.configured_ids,
        "channel_names": [channel.name for channel in route.deliverable],
        "skipped": [{"id": s.id, "reason": s.reason} for s in route.skipped],
        "status": outcome.status,
        "results": outcome.results,
    }
    rule = "account default" if route.source == "account_default" else "monitor rule"

    if route.mode == "suppress":
        return "suppressed", "Alert suppressed — this event is turned off for this monitor", meta
    if route.mode == "invalid":
        return "not_delivered", "Alert not sent — the monitor's routing rule is invalid", meta
    if route.status == "no_recipients":
        skipped = ", ".join(
            f"channel {s.id} ({s.reason})" if s.name is None else f"{s.name} ({s.reason})"
            for s in route.skipped
        )
        message = "Alert not sent — no available channels"
        if skipped:
            message = f"{message} ({skipped})"
        return "not_delivered", message, meta
    if outcome.status == "failed":
        return "notified", f"Alert delivery failed — {rule}: {'; '.join(outcome.results)}", meta
    return "notified", f"Alert sent — {rule}: {'; '.join(outcome.results)}", meta


@dataclass(slots=True)
class Alert:
    kind: str  # "down" | "recovered"
    title: str
    body: str
    payload: dict[str, Any]


def build_alert(monitor: Monitor, incident: Incident, *, recovered: bool) -> Alert:
    """Render an alert.

    Timestamps fall back to "now" because this is also called with an
    in-memory incident — the channel test endpoint builds one that is never
    written, and a None here would crash the very button meant to prove a
    channel works.
    """
    started_at = incident.started_at or utcnow()
    resolved_at = incident.resolved_at or utcnow()
    if recovered:
        downtime = format_duration(incident.duration_seconds)
        return Alert(
            kind="recovered",
            title=f"🟢 {monitor.name} recovered",
            body=(
                f"**Monitor:** {monitor.name}\n"
                f"**URL:** {monitor.url}\n"
                f"**Downtime:** {downtime}\n"
                f"**Recovered:** {resolved_at.isoformat()}"
            ),
            payload={
                "event": "monitor.recovered",
                "monitor": {"id": monitor.id, "name": monitor.name, "url": monitor.url},
                "incident_id": incident.id,
                "downtime_seconds": incident.duration_seconds,
            },
        )
    return Alert(
        kind="down",
        title=f"🔴 {monitor.name} is DOWN",
        body=(
            f"**Monitor:** {monitor.name}\n"
            f"**URL:** {monitor.url}\n"
            f"**Reason:** {incident.reason}\n"
            f"**Failed checks:** {incident.failure_count}\n"
            f"**Detected:** {started_at.isoformat()}"
        ),
        payload={
            "event": "monitor.down",
            "monitor": {"id": monitor.id, "name": monitor.name, "url": monitor.url},
            "incident_id": incident.id,
            "reason": incident.reason,
            "failure_count": incident.failure_count,
        },
    )


async def dispatch(
    db: Session, monitor: Monitor, alert: Alert, *, recovered: bool
) -> DispatchOutcome:
    """Resolve the monitor's rule and deliver to the channels it allows.

    The monitor is refreshed first so the applied rule is always the committed
    one: the "Run check now" path holds a request-scoped instance across an
    awaited network check, and a routing change made meanwhile must not be
    ignored (nor may a stale rule be applied only to manual checks).
    """
    db.refresh(monitor)
    route = resolve_route(db, monitor, recovered=recovered)

    results: list[str] = []
    delivered = 0
    for channel in route.deliverable:
        ok, detail = await _send(channel, alert)
        channel.last_used_at = utcnow()
        if ok:
            delivered += 1
            channel.delivered_count += 1
            channel.last_error = None
        else:
            channel.failed_count += 1
            channel.last_error = detail[:255]
        results.append(f"{channel.name}: {detail}")
    db.commit()

    if route.mode == "suppress":
        status = "suppressed"
    elif route.mode == "invalid":
        status = "invalid_config"
    elif not route.deliverable:
        status = "no_recipients"
    elif delivered:
        status = "delivered"
    else:
        status = "failed"
    return DispatchOutcome(route=route, results=results, status=status)


async def _send(channel: NotificationChannel, alert: Alert) -> tuple[bool, str]:
    if settings.notifications_dry_run:
        # Rendered and recorded, never sent: used by demos and the test suite.
        logger.info("[dry-run] %s → %s: %s", channel.type, channel.name, alert.title)
        return True, "dry-run (not sent)"

    try:
        return await _deliver(channel, alert)
    except UnsafeTargetError as exc:
        return False, str(exc)
    except httpx.HTTPError as exc:
        # The URL may embed a token, so the type is reported, never the URL.
        return False, f"Network error: {type(exc).__name__}"
    except Exception as exc:  # noqa: BLE001 - a broken channel must not stop the engine
        logger.exception("Notification failed for channel %s", channel.id)
        return False, f"Delivery error: {type(exc).__name__}"


async def _deliver(channel: NotificationChannel, alert: Alert) -> tuple[bool, str]:
    client = get_client()
    config = channel.config or {}

    if channel.type == ChannelType.DISCORD:
        url = _secret(config, "webhook_url")
        if not url:
            return False, "No webhook URL configured"
        validate_target(url, require_https=True)
        response = await client.post(
            url,
            json={"content": f"{alert.title}\n\n{alert.body}"},
            timeout=10.0,
        )
        return _http_result(response, (200, 204))

    if channel.type == ChannelType.TELEGRAM:
        token = _secret(config, "bot_token")
        chat_id = config.get("chat_id")
        if not token or not chat_id:
            return False, "Bot token or chat ID missing"
        # The token is part of the URL, so the URL itself is a credential and
        # is never logged or returned.
        response = await client.post(
            f"{TELEGRAM_API}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": f"{alert.title}\n\n{_plain(alert.body)}"},
            timeout=10.0,
        )
        return _http_result(response, (200,))

    if channel.type == ChannelType.WEBHOOK:
        url = _secret(config, "url")
        if not url:
            return False, "No URL configured"
        validate_target(url)
        headers = {
            key: str(value) for key, value in (config.get("headers") or {}).items()
        }
        response = await client.post(url, json=alert.payload, headers=headers, timeout=10.0)
        return _http_result(response, tuple(range(200, 300)))

    return False, f"Unknown channel type '{channel.type}'"


def _secret(config: dict[str, Any], key: str) -> str | None:
    value = config.get(key)
    if isinstance(value, dict) and "__enc__" in value:
        return decrypt_secret(value["__enc__"])
    return value if isinstance(value, str) else None


def _http_result(response: httpx.Response, accepted: tuple[int, ...]) -> tuple[bool, str]:
    if response.status_code in accepted:
        return True, f"delivered ({response.status_code})"
    return False, f"rejected with {response.status_code}"


def _plain(markdown: str) -> str:
    return markdown.replace("**", "")
