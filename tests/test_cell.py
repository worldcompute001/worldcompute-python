"""Hardware-free broker and LiveKit cell client contract tests."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from worldcompute import ControlsError, OutcomeUnknown, WorldCompute


class Room:
    """Record caller-bound RPCs without connecting to LiveKit."""

    def __init__(self) -> None:
        self.remote_participants = {"wc-cell-lab": object()}
        self.local_participant = self
        self.calls: list[dict] = []
        self.connected = False
        self.disconnected = False
        self.fail_start = False
        self.handlers = {}

    async def connect(self, url: str, token: str) -> None:
        assert (url, token) == ("wss://live.test", "room-token")
        self.connected = True

    async def disconnect(self) -> None:
        self.disconnected = True

    def on(self, event: str, callback) -> None:
        self.handlers[event] = callback

    async def perform_rpc(self, **kwargs) -> str:
        assert kwargs["destination_identity"] == "wc-cell-lab"
        assert kwargs["method"] == "wc.cell.v1"
        payload = json.loads(kwargs["payload"])
        assert payload["permission"] == "signed-permission"
        self.calls.append(payload)
        operation = payload["operation"]
        if operation == "move.start" and self.fail_start:
            raise TimeoutError("lost response")
        if operation == "status.get":
            result = {"fresh": True, "joints": {"position_rad": [0] * 6}}
        elif operation == "poses.list":
            result = {"success": True, "names": ["home"]}
        elif operation == "move.start":
            result = {"ok": True, "state": "queued"}
        elif operation == "move.cancel":
            result = {"ok": True, "state": "canceled"}
        elif operation == "move.status":
            result = {"ok": True, "state": "succeeded", "confirmed": False,
                      "endpoint_error": {"largest_joint": "joint5", "largest_joint_error_rad": .01}}
        elif operation == "mode.set":
            result = {"success": True, "mode": payload["args"]["mode"]}
        else:
            result = {"success": True}
        return json.dumps({"ok": True, "result": result})


def grant(access: str = "control") -> dict:
    """Return one broker-shaped access assignment."""
    return {"cell_id": "lab", "access": access, "permission": "signed-permission",
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
            "livekit": {"url": "wss://live.test", "room": "room", "identity": "operator",
                        "token": "room-token"}}


@pytest.mark.asyncio
async def test_discover_claim_move_and_release() -> None:
    room = Room()
    requests = []

    def respond(request):
        requests.append(request)
        assert request.headers["authorization"] == "Bearer oauth-token"
        if request.url.path == "/v1/cells":
            return httpx.Response(200, json={"cells": [{"id": "lab", "online": True}]})
        assert request.url.path == "/v1/cells/lab/access"
        assert json.loads(request.content) == {"access": "control"}
        return httpx.Response(200, json=grant())

    async with httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(respond)) as broker:
        async with WorldCompute(access_token="oauth-token", broker_url="https://api.test",
                                broker_http=broker, room_factory=lambda: room) as wc:
            assert (await wc.cells())[0]["id"] == "lab"
            async with wc.cell("lab", access="control") as cell:
                assert (await cell.status())["fresh"]
                assert await cell.poses() == ["home"]
                request_id = await cell.goto("home", duration_s=2)
                result = await cell.wait(request_id)
                assert result["state"] == "succeeded"
                assert result["confirmed"] is False
                assert result["endpoint_error"]["largest_joint"] == "joint5"
                await cell.gravity()
    assert room.connected and room.disconnected
    assert [call["operation"] for call in room.calls] == [
        "control.claim", "status.get", "poses.list", "move.start", "move.status",
        "mode.set", "control.release"]
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_observer_cannot_move_and_lost_submit_has_stable_id() -> None:
    room = Room()

    def respond(request):
        access = json.loads(request.content)["access"]
        return httpx.Response(200, json=grant(access))

    async with httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(respond)) as broker:
        async with WorldCompute(access_token="token", broker_url="https://api.test",
                                broker_http=broker, room_factory=lambda: room) as wc:
            async with wc.cell("lab") as cell:
                with pytest.raises(ControlsError):
                    await cell.goto("home")
        room.disconnected = False
        async with WorldCompute(access_token="token", broker_url="https://api.test",
                                broker_http=broker, room_factory=lambda: room) as wc:
            with pytest.raises(OutcomeUnknown) as error:
                async with wc.cell("lab", access="control") as cell:
                    room.fail_start = True
                    await cell.goto("home")
            assert len(error.value.request_id) == 32
            assert [call["operation"] for call in room.calls][-2:] == ["move.cancel", "control.release"]
    assert room.disconnected


@pytest.mark.asyncio
async def test_context_cancels_unfinished_move_before_release() -> None:
    room = Room()
    async with httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=grant()))) as broker:
        async with WorldCompute(access_token="token", broker_url="https://api.test",
                                broker_http=broker, room_factory=lambda: room) as wc:
            async with wc.cell("lab", access="control") as cell:
                await cell.gripper(.5)
    assert [call["operation"] for call in room.calls][-2:] == ["move.cancel", "control.release"]


@pytest.mark.asyncio
async def test_broker_denial_never_connects_room() -> None:
    room = Room()
    async with httpx.AsyncClient(base_url="https://api.test", transport=httpx.MockTransport(
            lambda request: httpx.Response(403, json={"error": "access_denied"}))) as broker:
        async with WorldCompute(access_token="token", broker_url="https://api.test",
                                broker_http=broker, room_factory=lambda: room) as wc:
            with pytest.raises(ControlsError, match="access_denied"):
                async with wc.cell("lab", access="control"):
                    pass
    assert not room.connected


def test_reject_insecure_broker_origin() -> None:
    with pytest.raises(ValueError):
        WorldCompute(broker_url="http://api.example.org")
