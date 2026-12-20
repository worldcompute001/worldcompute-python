"""The installed quickstart selects cells without using the older station route."""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest

from worldcompute import quickstart


class Cell:
    """Record only the operations that the quickstart should invoke."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def status(self) -> dict:
        self.calls.append(("status",))
        return {"fresh": True}

    async def poses(self) -> list[str]:
        self.calls.append(("poses",))
        return ["home"]

    async def goto(self, name: str, *, duration_s: float | None = None) -> str:
        self.calls.append(("goto", name, duration_s))
        return "move-id"

    async def wait(self, request_id: str) -> dict:
        self.calls.append(("wait", request_id))
        return {"state": "succeeded", "confirmed": False}


class Client:
    """Fake website login and broker cell discovery."""

    def __init__(self, **kwargs) -> None:
        self.options = kwargs
        self.access_token = None
        self.login_options: dict = {}
        self.selected: tuple[str, str] | None = None
        self.cell_session = Cell()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_errors):
        return None

    async def login(self, **kwargs):
        self.login_options = kwargs

    async def cells(self) -> list[dict]:
        return [{"id": "yam-lab", "name": "YAM lab", "online": True}]

    @asynccontextmanager
    async def cell(self, cell_id: str, *, access: str):
        self.selected = (cell_id, access)
        yield self.cell_session

    def robot(self, *_args, **_kwargs):
        raise AssertionError("The cell quickstart must not use the SO100 station")


@pytest.mark.asyncio
async def test_quickstart_reads_broker_cell_by_default(monkeypatch, capsys) -> None:
    client = Client()
    monkeypatch.setattr(quickstart.worldcompute, "WorldCompute", lambda **kwargs: client)
    await quickstart.main(["--no-browser"])
    assert client.selected == ("yam-lab", "observe")
    assert client.login_options["physical"] is False
    assert client.cell_session.calls == [("status",), ("poses",)]
    assert "YAM lab" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_explicit_pose_requests_cell_control(monkeypatch) -> None:
    client = Client()
    monkeypatch.setattr(quickstart.worldcompute, "WorldCompute", lambda **kwargs: client)
    await quickstart.main(["--cell", "yam-lab", "--goto", "home", "--duration", "5"])
    assert client.selected == ("yam-lab", "control")
    assert client.login_options["physical"] is True
    assert client.cell_session.calls == [("status",), ("poses",), ("goto", "home", 5),
                                         ("wait", "move-id")]


@pytest.mark.asyncio
async def test_duration_requires_a_pose() -> None:
    with pytest.raises(SystemExit):
        await quickstart.main(["--duration", "5"])
