"""Connect to a broker cell and inspect it, with optional explicit commands."""

from __future__ import annotations

import argparse
import asyncio
import json

import worldcompute


def _parser() -> argparse.ArgumentParser:
    """Build the command line for the cell demo and legacy robot example."""
    parser = argparse.ArgumentParser(description="Connect to a World Compute cell")
    parser.add_argument("--cell", help="Cell ID; otherwise use the first online cell")
    parser.add_argument("--control", action="store_true", help="Claim control of the selected cell")
    parser.add_argument("--goto", metavar="POSE", help="Move to a saved pose (implies --control)")
    parser.add_argument("--duration", type=float, help="Duration in seconds for --goto")
    parser.add_argument("--broker-url",
                        help="Broker HTTPS origin")
    parser.add_argument("--robot", help="Use the older SO100 route for this robot ID")
    parser.add_argument("--physical", action="store_true", help="Use physical mode with --robot")
    parser.add_argument("--base-url", default="https://worldcompute.org")
    parser.add_argument("--no-browser", action="store_true", help="Print the login URL")
    parser.add_argument("--login-method", choices=("device", "loopback"), default="device")
    return parser


async def main(argv: list[str] | None = None) -> None:
    """Sign in and run one bounded cell example.

    Args:
        argv: Optional command line arguments for tests.

    Raises:
        SystemExit: If the selected cell is unavailable or arguments conflict.
    """
    parser = _parser()
    args = parser.parse_args(argv)
    if args.robot and (args.cell or args.control or args.goto or args.duration is not None):
        parser.error("--robot cannot be combined with cell options")
    if args.physical and not args.robot:
        parser.error("--physical is for --robot; use --control for a cell")
    if args.duration is not None and not args.goto:
        parser.error("--duration requires --goto")
    if args.duration is not None and not 0.02 <= args.duration <= 3600:
        parser.error("--duration must be between 0.02 and 3600 seconds")

    control = args.control or bool(args.goto)
    async with worldcompute.WorldCompute(base_url=args.base_url, broker_url=args.broker_url) as wc:
        if not wc.access_token:
            await wc.login(physical=control or args.physical,
                           open_browser=not args.no_browser, method=args.login_method)
        if args.robot:
            mode = "physical" if args.physical else "simulation"
            async with wc.robot(args.robot, mode=mode) as robot:
                request_id = await robot.reset()
                print("Measured completion:", await robot.wait(request_id))
            return

        cells = await wc.cells()
        selected = next((cell for cell in cells if cell["id"] == args.cell), None) if args.cell else \
            next((cell for cell in cells if cell.get("online")), None)
        if selected is None:
            if args.cell:
                raise worldcompute.ControlsError(f"Cell {args.cell!r} is not granted to this account")
            raise worldcompute.ControlsError("No online cells are granted to this account")
        if not selected.get("online"):
            raise worldcompute.ControlsError(f"Cell {selected['id']!r} is offline; start its cell gateway")
        print(f"Cell: {selected['id']} ({selected['name']})")
        async with wc.cell(selected["id"], access="control" if control else "observe") as cell:
            print("Status:", json.dumps(await cell.status(), indent=2))
            print("Saved poses:", ", ".join(await cell.poses()))
            if args.goto:
                request_id = await cell.goto(args.goto, duration_s=args.duration)
                print("Move result:", json.dumps(await cell.wait(request_id), indent=2))


def run() -> None:
    """Invoke the async quickstart from the console entry point."""
    try:
        asyncio.run(main())
    except worldcompute.ControlsError as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    run()
