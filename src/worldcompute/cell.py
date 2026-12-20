"""Broker-backed cell operations over the caller-aware LiveKit gateway."""

from __future__ import annotations

import asyncio
import json
import math
import time
import typing
import uuid
from datetime import datetime, timezone

from .session import ControlsError, OutcomeUnknown

_TERMINAL = frozenset(("succeeded", "aborted", "canceled", "rejected"))


class CellSession:
    """One broker-granted LiveKit participant and local cell control claim.

    Args:
        participant: Connected LiveKit local participant.
        station: Cell participant identity supplied by the broker convention.
        grant: Broker access response with signed permission and expiry.
    """

    def __init__(self, participant: typing.Any, station: str, grant: dict[str, typing.Any]) -> None:
        self.participant = participant
        self.station = station
        self.cell_id = grant["cell_id"]
        self.access = grant["access"]
        self._permission = grant["permission"]
        self._expires = datetime.fromisoformat(grant["expires_at"].replace("Z", "+00:00"))
        if self._expires.tzinfo is None:
            raise ControlsError("Broker permission expiry must include a timezone")
        self._active_moves: set[str] = set()
        self._claimed = False
        self.closed = False
        self.failure: Exception | None = None

    async def _rpc(self, operation: str, args: dict[str, typing.Any] | None = None,
                   *, motion_id: str | None = None) -> dict[str, typing.Any]:
        if self.closed or self.failure:
            raise ControlsError("Cell session is disconnected or closed")
        if datetime.now(timezone.utc) >= self._expires:
            raise ControlsError("Cell permission expired; open a new cell session")
        payload = json.dumps({"version": 1, "operation": operation,
                              "permission": self._permission, "args": args or {}}, allow_nan=False)
        try:
            raw = await self.participant.perform_rpc(destination_identity=self.station,
                                                     method="wc.cell.v1", payload=payload,
                                                     response_timeout=10)
            response = json.loads(raw)
        except Exception as error:
            if motion_id is not None:
                raise OutcomeUnknown(motion_id) from error
            raise ControlsError(f"Cell RPC failed: {operation}") from error
        if not isinstance(response, dict) or response.get("ok") is not True:
            code = response.get("error", "invalid_response") if isinstance(response, dict) else "invalid_response"
            raise ControlsError(f"Cell rejected {operation}: {code}")
        result = response.get("result")
        if not isinstance(result, dict):
            raise ControlsError("Cell returned an invalid result")
        return result

    async def status(self) -> dict[str, typing.Any]:
        """Return the last ROS state snapshot and its freshness."""
        return await self._rpc("status.get")

    async def info(self) -> dict[str, typing.Any]:
        """Return the device information exposed by the local controls API."""
        return await self._rpc("device.info")

    async def poses(self) -> list[str]:
        """List saved pose names."""
        result = await self._rpc("poses.list")
        if not result.get("success"):
            raise ControlsError(result.get("message", "Could not list poses"))
        return result["names"]

    async def get_pose(self, name: str) -> dict[str, typing.Any]:
        """Read one saved pose without moving the cell."""
        result = await self._rpc("poses.get", {"name": name})
        if not result.get("success"):
            raise ControlsError(result.get("message", "Pose unavailable"))
        return result

    async def save_pose(self, name: str) -> dict[str, typing.Any]:
        """Save the current pose through the existing controls service."""
        self._require_control()
        result = await self._rpc("poses.save", {"name": name})
        if not result.get("success"):
            raise ControlsError(result.get("message", "Could not save pose"))
        return result

    def _require_control(self) -> None:
        if self.access != "control" or not self._claimed:
            raise ControlsError("Cell control claim is required")

    async def claim(self) -> None:
        """Acquire the cell's remote control slot."""
        if self.access != "control":
            raise ControlsError("Control access is required")
        await self._rpc("control.claim")
        self._claimed = True

    async def mode(self, mode: str) -> dict[str, typing.Any]:
        """Set an existing controls mode: gravity, hold, or zero_torque."""
        self._require_control()
        result = await self._rpc("mode.set", {"mode": mode})
        if not result.get("success"):
            raise ControlsError(result.get("message", "Mode change failed"))
        return result

    async def gravity(self) -> dict[str, typing.Any]:
        """Switch to the local gravity mode."""
        return await self.mode("gravity")

    async def hold(self) -> dict[str, typing.Any]:
        """Request the local hold mode."""
        return await self.mode("hold")

    async def zero_torque(self) -> dict[str, typing.Any]:
        """Request the local zero torque mode."""
        return await self.mode("zero_torque")

    async def move(self, kind: str, *, duration_s: float | None = None,
                   request_id: str | None = None, **target: typing.Any) -> str:
        """Submit a native move and return its stable request ID, not completion.

        Args:
            kind: ``named``, ``gripper``, ``joints``, or ``pose``.
            duration_s: Optional native I2RT duration in seconds.
            request_id: Lowercase UUID hex to correlate an uncertain submission.
            **target: Kind-specific target fields.

        Returns:
            Request ID for ``wait`` or ``cancel``.
        """
        self._require_control()
        request_id = request_id or uuid.uuid4().hex
        args = {"request_id": request_id, "kind": kind, **target}
        if duration_s is not None:
            args["duration_s"] = duration_s
        try:
            result = await self._rpc("move.start", args, motion_id=request_id)
        except OutcomeUnknown:
            # The gateway may have accepted the move before its reply was lost.
            # Retain the ID so context cleanup can request cancellation.
            self._active_moves.add(request_id)
            raise
        if not result.get("ok"):
            raise ControlsError(result.get("message", "Move rejected"))
        if result.get("state") not in _TERMINAL:
            self._active_moves.add(request_id)
        return request_id

    async def goto(self, name: str, *, duration_s: float | None = None) -> str:
        """Move to a saved named pose."""
        return await self.move("named", name=name, duration_s=duration_s)

    async def gripper(self, opening: float, *, duration_s: float | None = None) -> str:
        """Move the gripper to a normalized opening from zero to one."""
        return await self.move("gripper", opening=opening, duration_s=duration_s)

    async def joints(self, positions_rad: list[float], *, duration_s: float | None = None) -> str:
        """Move six arm joints to absolute radians."""
        return await self.move("joints", joints_rad=positions_rad, duration_s=duration_s)

    async def pose(self, xyz: list[float], xyzw: list[float], *, duration_s: float | None = None) -> str:
        """Move to an XYZ meter and XYZW quaternion target."""
        return await self.move("pose", xyz=xyz, xyzw=xyzw, duration_s=duration_s)

    async def move_status(self, request_id: str) -> dict[str, typing.Any]:
        """Read a move's local lifecycle and measured endpoint result."""
        self._require_control()
        result = await self._rpc("move.status", {"request_id": request_id})
        if result.get("state") in _TERMINAL:
            self._active_moves.discard(request_id)
        return result

    async def cancel(self, request_id: str) -> dict[str, typing.Any]:
        """Request cancellation of one active local move."""
        self._require_control()
        result = await self._rpc("move.cancel", {"request_id": request_id})
        if result.get("state") in _TERMINAL:
            self._active_moves.discard(request_id)
        return result

    async def wait(self, request_id: str, *, timeout: float = 60) -> dict[str, typing.Any]:
        """Poll until the local move reaches a terminal state.

        Returns:
            Final report, including ``confirmed`` and endpoint errors. A
            successful action can still have ``confirmed=False``.
        """
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = await self.move_status(request_id)
            if result.get("state") in _TERMINAL:
                return result
            await asyncio.sleep(.1)
        raise OutcomeUnknown(request_id)

    async def close(self) -> None:
        """Cancel tracked moves, release remote ownership, and close the session."""
        if self.closed:
            return
        try:
            for request_id in tuple(self._active_moves):
                await self.cancel(request_id)
                if request_id in self._active_moves:
                    await self.wait(request_id, timeout=5)
            if self._claimed and not self._active_moves:
                await self._rpc("control.release")
                self._claimed = False
        finally:
            self.closed = True
