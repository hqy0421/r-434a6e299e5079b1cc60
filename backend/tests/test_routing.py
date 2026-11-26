"""Per-monitor alert routing: which channels an event goes to, and confirming it.

The suite runs in dry-run mode, so "delivered" means a channel's counter moved;
an alert never leaves the process.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from app.db.session import SessionLocal, ensure_monitor_routing_columns
from app.models import Monitor
from tests.conftest import DEMO_BASE, PASSWORD


def _channels(client: TestClient) -> dict[str, int]:
    return {c["name"]: c["delivered_count"] for c in client.get("/api/channels").json()}


def _fail(client: TestClient, monitor_id: int) -> dict:
    """Point the monitor at a failing target, then run a manual check."""
    client.patch(f"/api/monitors/{monitor_id}", json={"url": f"{DEMO_BASE}/demo/error"})
    return client.post(f"/api/monitors/{monitor_id}/check").json()


def _recover(client: TestClient, monitor_id: int) -> dict:
    client.patch(f"/api/monitors/{monitor_id}", json={"url": f"{DEMO_BASE}/demo/healthy"})
    return client.post(f"/api/monitors/{monitor_id}/check").json()


def _incident(client: TestClient, monitor_id: int) -> dict:
    return client.get(f"/api/monitors/{monitor_id}/incidents").json()["items"][0]


def _login(client: TestClient, email: str) -> None:
    client.cookies.clear()
    client.post("/api/auth/login", json={"email": email, "password": PASSWORD})


# -- requirement 4: no rule keeps the legacy behaviour -----------------------
def test_no_rule_keeps_sending_to_every_enabled_account_channel(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    make_channel("Ops")
    make_channel("Prod", enabled=False)  # a disabled channel was never a legacy target
    monitor = make_monitor("/demo/error", failure_threshold=1, name="Deploy")

    _fail(auth_client, monitor["id"])

    assert _channels(auth_client) == {"Ops": 1, "Prod": 0}
    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["routing"]["down"]["mode"] == "inherit"
    assert detail["routing"]["down"]["status"] == "active"
    # The applied rule is recorded on the incident, structured rather than parsed.
    assert _incident(auth_client, monitor["id"])["timeline"][-1]["meta"]["source"] == "account_default"


# -- requirements 1, 5: a dedicated rule per event, and suppression ----------
def test_failure_and_recovery_can_go_to_different_channels(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    prod = make_channel("Prod on-call")
    drill = make_channel("Drill line")
    monitor = make_monitor("/demo/error", failure_threshold=1, name="Rehearsal")
    auth_client.patch(
        f"/api/monitors/{monitor['id']}",
        json={
            "notify_down_channel_ids": [drill["id"]],
            "notify_recovered_channel_ids": [prod["id"]],
        },
    )

    failed = _fail(auth_client, monitor["id"])
    assert failed["alert_routing"]["status"] == "active"
    assert _channels(auth_client) == {"Prod on-call": 0, "Drill line": 1}

    _recover(auth_client, monitor["id"])
    assert _channels(auth_client) == {"Prod on-call": 1, "Drill line": 1}

    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["routing"]["down"]["source"] == "monitor"
    assert detail["routing"]["down"]["configured_channel_ids"] == [drill["id"]]


def test_an_empty_list_suppresses_the_failure_and_recovery_still_notifies(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    make_channel("Ops")
    # Explicit ``[]`` at creation must survive — a ``default=list`` column would
    # suppress every monitor, so this guards that trap too.
    monitor = make_monitor(
        "/demo/error", failure_threshold=1, name="Quiet down", notify_down_channel_ids=[]
    )
    assert monitor["notify_down_channel_ids"] == []

    failed = _fail(auth_client, monitor["id"])
    assert failed["alert_routing"]["status"] == "suppressed"
    assert _channels(auth_client) == {"Ops": 0}
    assert _incident(auth_client, monitor["id"])["timeline"][-1]["kind"] == "suppressed"

    _recover(auth_client, monitor["id"])  # recovery inherits → account default
    assert _channels(auth_client) == {"Ops": 1}


# -- tri-state PATCH: null resets, and a rejected rule changes nothing --------
def test_patch_null_resets_to_the_account_default(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    make_channel("Ops")
    monitor = make_monitor()
    auth_client.patch(f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": []})
    assert auth_client.get(f"/api/monitors/{monitor['id']}").json()["notify_down_channel_ids"] == []

    auth_client.patch(f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": None})
    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["notify_down_channel_ids"] is None
    assert detail["routing"]["down"]["mode"] == "inherit"


def test_a_rejected_rule_leaves_the_previous_routing_and_other_fields_intact(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    make_channel("Ops")
    monitor = make_monitor("/demo/error", failure_threshold=1)
    auth_client.patch(f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": []})
    before = auth_client.get(f"/api/monitors/{monitor['id']}").json()

    # Paused *and* an unknown channel in the same request: nothing may stick.
    rejected = auth_client.patch(
        f"/api/monitors/{monitor['id']}",
        json={"enabled": False, "notify_down_channel_ids": [999_999]},
    )
    assert rejected.status_code == 422
    assert rejected.json()["error"]["code"] == "unknown_channel"

    after = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert after["enabled"] is True
    assert after["notify_down_channel_ids"] == before["notify_down_channel_ids"]


# -- requirement 2: ownership ---------------------------------------------
def test_a_channel_from_another_account_cannot_be_bound(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    auth_client.post("/api/auth/logout")
    auth_client.cookies.clear()
    auth_client.post("/api/auth/register", json={"email": "other@example.com", "password": PASSWORD})
    other_channel_id = make_channel("Other tenant")["id"]

    _login(auth_client, "dev@example.com")
    monitor = make_monitor()

    patched = auth_client.patch(
        f"/api/monitors/{monitor['id']}",
        json={"notify_recovered_channel_ids": [other_channel_id]},
    )
    assert patched.status_code == 422
    created = auth_client.post(
        "/api/monitors",
        json={
            "name": "Nope",
            "url": f"{DEMO_BASE}/demo/healthy",
            "notify_down_channel_ids": [other_channel_id],
        },
    )
    assert created.status_code == 422


# -- requirement 6: disabled / removed channels are never delivered to --------
def test_a_disabled_bound_channel_is_skipped_not_substituted(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    ops = make_channel("Ops")
    make_channel("Fallback")
    monitor = make_monitor("/demo/error", failure_threshold=1)
    auth_client.patch(f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": [ops["id"]]})

    auth_client.patch(f"/api/channels/{ops['id']}", json={"enabled": False})
    result = _fail(auth_client, monitor["id"])
    assert result["alert_routing"]["status"] == "no_recipients"
    # The account default is not used as a fallback: only "Ops" was chosen.
    assert _channels(auth_client) == {"Ops": 0, "Fallback": 0}

    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["routing"]["down"]["skipped"] == [
        {"id": ops["id"], "name": "Ops", "reason": "disabled"}
    ]


def test_a_deleted_bound_channel_is_recorded_as_removed(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    ops = make_channel("Ops")
    monitor = make_monitor("/demo/error", failure_threshold=1)
    auth_client.patch(f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": [ops["id"]]})
    auth_client.delete(f"/api/channels/{ops['id']}")

    result = _fail(auth_client, monitor["id"])  # must not crash
    assert result["alert_routing"]["status"] == "no_recipients"
    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["routing"]["down"]["skipped"] == [
        {"id": ops["id"], "name": None, "reason": "removed"}
    ]
    assert _incident(auth_client, monitor["id"])["timeline"][-1]["kind"] == "not_delivered"


# -- requirement 7: manual and automatic use the same rule -------------------
async def test_manual_and_automatic_checks_apply_the_same_rule(
    auth_client: TestClient, make_channel
) -> None:
    from app.db.base import utcnow
    from app.services.scheduler import MonitorScheduler

    make_channel("Ops")
    # Automatic path: a monitor with the event suppressed, claimed and worked
    # exactly as the loop runs it.
    automatic = auth_client.post(
        "/api/monitors",
        json={
            "name": "Auto",
            "url": f"{DEMO_BASE}/demo/error",
            "failure_threshold": 1,
            "notify_down_channel_ids": [],
        },
    ).json()
    with SessionLocal() as db:
        db.get(Monitor, automatic["id"]).next_check_at = utcnow()
        db.commit()
    engine = MonitorScheduler()
    await engine.tick()
    await asyncio.wait_for(asyncio.gather(*engine._workers), timeout=10)

    # Manual path: the same configuration reached through the button.
    manual = auth_client.post(
        "/api/monitors",
        json={
            "name": "Manual",
            "url": f"{DEMO_BASE}/demo/error",
            "failure_threshold": 1,
            "notify_down_channel_ids": [],
        },
    ).json()
    auth_client.post(f"/api/monitors/{manual['id']}/check")

    assert _channels(auth_client) == {"Ops": 0}
    for monitor_id in (automatic["id"], manual["id"]):
        entries = _incident(auth_client, monitor_id)["timeline"]
        suppressed = [entry for entry in entries if entry["kind"] == "suppressed"]
        assert suppressed, entries
        assert suppressed[-1]["meta"]["source"] == "monitor"
        assert suppressed[-1]["meta"]["configured_channel_ids"] == []


# -- malformed stored value fails closed -------------------------------------
@pytest.mark.parametrize("stored", [{"not": "a list"}, [0, "junk"]], ids=["dict", "unusable-list"])
def test_a_malformed_stored_rule_fails_closed(
    auth_client: TestClient, make_monitor, make_channel, stored
) -> None:
    make_channel("Ops")
    monitor = make_monitor("/demo/error", failure_threshold=1)

    with SessionLocal() as db:
        db.get(Monitor, monitor["id"]).notify_down_channel_ids = stored
        db.commit()

    result = _fail(auth_client, monitor["id"])  # must not raise
    assert result["alert_routing"]["mode"] == "invalid"
    assert _channels(auth_client) == {"Ops": 0}
    detail = auth_client.get(f"/api/monitors/{monitor['id']}").json()
    assert detail["routing"]["down"]["status"] == "invalid"


# -- the public page never exposes routing ------------------------------------
def test_the_public_status_page_hides_routing_and_channel_names(
    auth_client: TestClient, make_monitor, make_channel
) -> None:
    make_channel("Prod-Oncall-Secret-42")
    monitor = make_monitor("/demo/error", failure_threshold=1, name="Checkout")
    _fail(auth_client, monitor["id"])

    auth_client.post(
        "/api/status-pages",
        json={"slug": "leak-check", "title": "Leak check", "monitor_ids": [monitor["id"]]},
    )
    auth_client.cookies.clear()
    public = auth_client.get("/api/status/leak-check")

    assert public.status_code == 200
    assert "Prod-Oncall-Secret-42" not in public.text
    incidents = public.json()["incidents"]
    kinds = {entry["kind"] for incident in incidents for entry in incident["timeline"]}
    assert kinds <= {"detected", "failing", "resolved"}
    assert all("meta" not in entry for incident in incidents for entry in incident["timeline"])

    # The owner still sees the applied rule on the authenticated endpoint.
    _login(auth_client, "dev@example.com")
    owner = auth_client.get(f"/api/monitors/{monitor['id']}/incidents").json()
    assert owner["items"][0]["timeline"][-1]["kind"] == "notified"


# -- validation edges ---------------------------------------------------------
@pytest.mark.parametrize(
    "channel_ids",
    [[0], [-1], [1] * 60],
    ids=["zero", "negative", "over-cap"],
)
def test_invalid_route_lists_are_rejected(
    auth_client: TestClient, make_monitor, channel_ids: list[int]
) -> None:
    monitor = make_monitor()
    response = auth_client.patch(
        f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": channel_ids}
    )
    assert response.status_code == 422, response.text


def test_duplicate_ids_are_stored_once(auth_client: TestClient, make_monitor, make_channel) -> None:
    ops = make_channel("Ops")
    monitor = make_monitor()
    patched = auth_client.patch(
        f"/api/monitors/{monitor['id']}", json={"notify_down_channel_ids": [ops["id"], ops["id"]]}
    )
    assert patched.json()["notify_down_channel_ids"] == [ops["id"]]


# -- additive migration on an older database ---------------------------------
def test_the_routing_migration_upgrades_an_older_database(tmp_path) -> None:
    old = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with old.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE monitors (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, name TEXT)"
            )
        )

    ensure_monitor_routing_columns(old)
    columns = {column["name"] for column in inspect(old).get_columns("monitors")}
    assert {"notify_down_channel_ids", "notify_recovered_channel_ids"} <= columns

    ensure_monitor_routing_columns(old)  # idempotent
    assert {column["name"] for column in inspect(old).get_columns("monitors")} == columns
    old.dispose()
