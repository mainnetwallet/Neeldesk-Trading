"""Live agent activity: tracker behaviour, meeting-runner hook and ``GET /api/agents``."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from neeldesk.agents.activity import ROSTER, AgentActivityTracker
from neeldesk.agents.meeting import MeetingRunner, MeetingStatus
from neeldesk.api.app import create_app
from neeldesk.api.auth import AuthManager, hash_password
from neeldesk.config import Settings
from neeldesk.execution.validator import OrderValidator
from tests.test_meeting import base_payloads, make_request

PASSWORD = "pw-1234567890"


def by_role(snapshot: dict, role: str) -> dict:
    return next(a for a in snapshot["agents"] if a["role"] == role)


def test_snapshot_lists_all_eleven_agents_idle() -> None:
    snap = AgentActivityTracker().snapshot()
    assert [a["role"] for a in snap["agents"]] == [r for r, _, _ in ROSTER]
    assert len(snap["agents"]) == 11
    assert snap["working"] == 0
    assert all(a["status"] == "idle" for a in snap["agents"])
    assert snap["events"] == []


def test_started_then_finished_cycles_status() -> None:
    tracker = AgentActivityTracker()
    tracker.started("technical", task="technical on BTCUSDT", symbol="BTCUSDT", meeting_id="m1")
    snap = tracker.snapshot()
    assert snap["working"] == 1
    row = by_role(snap, "technical")
    assert row["status"] == "working" and row["symbol"] == "BTCUSDT" and row["busy_since"]

    tracker.finished("technical", summary="Answered technical", symbol="BTCUSDT", meeting_id="m1",
                     tokens_in=10, tokens_out=5)
    row = by_role(tracker.snapshot(), "technical")
    assert row["status"] == "idle" and row["task"] is None
    assert row["calls"] == 1 and row["tokens_in"] == 10 and row["tokens_out"] == 5
    assert row["last_action"] == "Answered technical"


def test_overlapping_calls_stay_working_until_the_last_finishes() -> None:
    tracker = AgentActivityTracker()
    tracker.started("critic", task="one")
    tracker.started("critic", task="two")
    tracker.finished("critic", summary="done one")
    assert by_role(tracker.snapshot(), "critic")["status"] == "working"
    tracker.finished("critic", summary="done two")
    assert by_role(tracker.snapshot(), "critic")["status"] == "idle"


def test_asking_a_teammate_shows_who_is_waiting_for_whom() -> None:
    tracker = AgentActivityTracker()
    tracker.asked("technical", "orderflow", symbol="BTCUSDT", meeting_id="m1")
    snap = tracker.snapshot()
    row = by_role(snap, "technical")
    assert row["status"] == "waiting" and row["waiting_on"] == ["orderflow"]
    assert row["task"] == "Waiting for Order-Flow Analyst" and row["busy_since"]
    assert row["symbol"] == "BTCUSDT" and row["meeting_id"] == "m1"
    assert snap["waiting"] == 1 and snap["working"] == 0

    tracker.answered("technical", "orderflow")
    row = by_role(tracker.snapshot(), "technical")
    assert row["status"] == "idle" and row["waiting_on"] == [] and row["task"] is None


def test_waiting_for_two_teammates_ends_only_when_both_have_answered() -> None:
    tracker = AgentActivityTracker()
    tracker.asked("head_trader", "bull")
    tracker.asked("head_trader", "bear")
    row = by_role(tracker.snapshot(), "head_trader")
    assert row["waiting_on"] == ["bull", "bear"]
    assert row["task"] == "Waiting for Bull Advocate, Bear Advocate"
    tracker.answered("head_trader", "bull")
    assert by_role(tracker.snapshot(), "head_trader")["status"] == "waiting"
    tracker.answered("head_trader", "bear")
    assert by_role(tracker.snapshot(), "head_trader")["status"] == "idle"


def test_working_beats_waiting_and_waiting_returns_when_the_call_ends() -> None:
    tracker = AgentActivityTracker()
    tracker.asked("orderflow", "derivatives")
    tracker.started("orderflow", task="answering a teammate")
    row = by_role(tracker.snapshot(), "orderflow")
    assert row["status"] == "working" and row["task"] == "answering a teammate"
    tracker.finished("orderflow", summary="done")
    row = by_role(tracker.snapshot(), "orderflow")
    assert row["status"] == "waiting" and row["waiting_on"] == ["derivatives"]
    tracker.answered("orderflow", "derivatives")
    assert by_role(tracker.snapshot(), "orderflow")["status"] == "idle"


def test_answered_without_a_matching_ask_is_harmless() -> None:
    tracker = AgentActivityTracker()
    tracker.answered("critic", "bull")
    assert by_role(tracker.snapshot(), "critic")["status"] == "idle"


def test_snapshot_waiting_list_is_a_copy() -> None:
    tracker = AgentActivityTracker()
    tracker.asked("technical", "bull")
    by_role(tracker.snapshot(), "technical")["waiting_on"].append("junk")
    assert by_role(tracker.snapshot(), "technical")["waiting_on"] == ["bull"]


def test_failure_is_counted_and_shown() -> None:
    tracker = AgentActivityTracker()
    tracker.started("news", task="news")
    tracker.failed("news", error="LLMError: boom")
    row = by_role(tracker.snapshot(), "news")
    assert row["status"] == "error" and row["errors"] == 1
    assert "boom" in row["last_error"]
    # The next successful call clears the error state.
    tracker.started("news", task="news")
    tracker.finished("news", summary="ok")
    assert by_role(tracker.snapshot(), "news")["status"] == "idle"


def test_events_are_newest_first_and_bounded() -> None:
    tracker = AgentActivityTracker()
    for i in range(350):
        tracker.note("bull", f"line {i}")
    events = tracker.snapshot(limit=1000)["events"]
    assert len(events) == 300
    assert events[0]["text"] == "line 349"
    assert tracker.snapshot(limit=5)["events"][0]["text"] == "line 349"
    assert len(tracker.snapshot(limit=5)["events"]) == 5


def test_notes_from_unknown_roles_do_not_add_rows() -> None:
    tracker = AgentActivityTracker()
    tracker.note("system", "meeting opened")
    assert len(tracker.snapshot()["agents"]) == 11


async def test_meeting_runner_reports_every_agent() -> None:
    from tests.conftest import ScriptedModel

    tracker = AgentActivityTracker()
    runner = MeetingRunner(ScriptedModel(base_payloads()), validator=OrderValidator(), activity=tracker)
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason

    snap = tracker.snapshot()
    assert snap["working"] == 0  # nothing left hanging
    for role in ("technical", "orderflow", "derivatives", "head_trader", "critic"):
        row = by_role(snap, role)
        assert row["calls"] >= 1, role
        assert row["symbol"] is None or row["symbol"] == "TESTUSDT"
    assert any(e["kind"] == "done" and e["symbol"] == "TESTUSDT" for e in snap["events"])


async def test_meeting_runner_works_without_a_tracker() -> None:
    from tests.conftest import ScriptedModel

    runner = MeetingRunner(ScriptedModel(base_payloads()), validator=OrderValidator())
    outcome = await runner.run(make_request())
    assert outcome.status is MeetingStatus.COMPLETED, outcome.reason


def _client(settings: Settings, services: dict) -> TestClient:
    auth = AuthManager(
        username="admin",
        password_hash=hash_password(PASSWORD, iterations=10_000),
        secret="s" * 64,
    )
    return TestClient(create_app(settings, services=services, auth=auth, control_token="control-token"))


def test_api_agents_requires_login(settings: Settings) -> None:
    client = _client(settings, {})
    assert client.get("/api/agents").status_code == 401


def test_api_agents_without_an_engine_is_empty(settings: Settings) -> None:
    client = _client(settings, {})
    assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200
    body = client.get("/api/agents").json()
    assert body["agents"] == [] and body["events"] == [] and body["working"] == 0


def test_api_agents_serves_the_tracker(settings: Settings) -> None:
    tracker = AgentActivityTracker()
    tracker.started("head_trader", task="plan on BTCUSDT", symbol="BTCUSDT")
    client = _client(settings, {"agents_provider": tracker.snapshot})
    assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200
    body = client.get("/api/agents?limit=10").json()
    assert body["working"] == 1
    assert len(body["agents"]) == 11
    assert by_role(body, "head_trader")["status"] == "working"
    assert body["events"][0]["role"] == "head_trader"
