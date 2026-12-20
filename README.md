# World Compute Python SDK

Control a registered World Compute robot from a Python program on your computer.
Use the same API for its simulated twin and physical arm. Source and primary
maintainer: [World Compute](https://github.com/worldcompute001), team@worldcompute.org.

**Alpha release:** [worldcompute 0.1.0a2](https://pypi.org/project/worldcompute/0.1.0a2/) is available on PyPI with device login by default.
The standalone quickstart has passed against the remote simulated twin: OAuth
login, LiveKit admission, measured reset completion, and stop/release. Physical
SDK reset also passed on SO100 with all six measured joints within 0.5° of the saved pose, followed by stop/release. Physical validation covered that reset. See the [World Compute Python guide](https://worldcompute.org/docs/controls) for setup and command examples.

## Install and run

Install and run without cloning:

```bash
python -m pip install worldcompute==0.1.0a2
worldcompute-quickstart
```

This is an alpha release; pin the version when evaluating the SDK.

Requires Python 3.11+, an online station, and outbound HTTPS/WebRTC connectivity.
Anyone can create a World Compute account and sign in. The default OAuth device
login prints a short code and opens the World Compute verification page. Sign in
and confirm the code in a browser on this computer or another device, including
a phone. The Python process polls the website over outbound HTTPS; it does not
open a local port. The code expires after ten minutes. The SDK keeps scoped tokens
in memory, so there is no API key to create or copy. If needed, the previous
desktop callback remains available with `await wc.login(method="loopback")` or
`worldcompute-quickstart --login-method loopback`; that method needs port 8765 free.

```bash
git clone https://github.com/worldcompute001/worldcompute-python.git
cd worldcompute-python
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
python examples/quickstart.py
```

The example opens account login, discovers registered arms, connects through
LiveKit, resets the **simulation**, polls measured completion, and stops/releases
the session. Simulation does not claim or move the physical arm. The station must
still be connected. The roster is configuration, not proof of motor readiness.

After the simulation succeeds, have an operator watch the arm and clear its path.
Use the ID of the arm you intend to move. For the installed SDK, run the physical reset with:

```bash
worldcompute-quickstart --robot so100 --physical
```

Type `RESET`, then sign in and confirm the terminal code in the browser. Physical sessions share
the playground queue. If another session owns the arm, wait for your turn.
A physical reset requires fresh motor readings and valid calibrated limits. Reset is not
an out-of-range recovery routine; missing motor limits must be resolved by the
operator. Stop holds position; it does not remove motor power.

## Your own program

```python
import asyncio
from worldcompute import WorldCompute

async def main():
    async with WorldCompute() as wc:
        await wc.login()  # use physical=True only when you need real motion
        robots = await wc.robots()
        if not robots:
            raise RuntimeError("No registered robot available")
        async with wc.robot(robots[0]['id'], mode="simulation") as robot:
            request_id = await robot.reset()
            print("Accepted request:", request_id)
            print("Measured completion:", await robot.wait(request_id))

asyncio.run(main())
```

## Broker cells (development)

The new cell API uses the same OAuth login, then asks the World Compute broker
for the cells granted to your account. The broker returns short-lived LiveKit
room access; the cell gateway verifies each RPC against your actual LiveKit
identity. This path is implemented in the SDK and cell repositories, but the
broker deployment and an end-to-end physical session are still pending. Until
`api.worldcompute.org` is deployed, pass the broker's HTTPS origin as
`broker_url=`. The earlier `wc.robot(...)` API remains available for its
existing SO100 station.

```python
import asyncio
from worldcompute import WorldCompute

async def main():
    async with WorldCompute(broker_url="https://api.worldcompute.org") as wc:
        await wc.login(physical=True)
        print(await wc.cells())
        async with wc.cell("YOUR_CELL_ID", access="control") as cell:
            print(await cell.status())
            print(await cell.poses())
            request_id = await cell.goto("home", duration_s=5)
            result = await cell.wait(request_id)
            print(result["state"], result["confirmed"], result.get("endpoint_error"))

asyncio.run(main())
```

Use `access="observe"` for read-only status, device info, and saved pose
inspection. Control access calls `control.claim` when entering the context and
releases it on exit. The API also exposes `save_pose`, `gravity`, `hold`,
`zero_torque`, `joints`, `pose`, `gripper`, `move_status`, and `cancel`. Joint
targets are six absolute radians; Cartesian targets use XYZ meters and an XYZW
quaternion; gripper opening is normalized from 0 to 1. Motion calls return a
request ID after acceptance. `wait` returns the terminal report, which may
have `confirmed=False` and an endpoint error. It never treats acceptance as
measured completion. The context attempts to cancel tracked moves before
releasing control; an uncertain cancellation is reported as `OutcomeUnknown`.
Broker permissions expire after ten minutes. Open a new cell context after
expiry; the SDK does not silently reconnect or replay motion.

OAuth credentials remain in memory. Access tokens refresh while making HTTP
requests. For automation an already authorized access token may be supplied via
`WC_ACCESS_TOKEN`; it expires and has no automatic refresh without a login grant.
Never share tokens, use browser cookies or embed the confidential ChatGPT secret.

## Commands

| Method | Input / behavior |
|---|---|
| `target(positions)` | Named joint targets, radians |
| `sequence_targets(waypoints)` | List of waypoints with a `positions` dictionary and optional `pause_ms` and `timeout_ms` |
| `follow(positions)` | Reliable updates of named target positions |
| `jog(velocities)` | Initialize a velocity stream, radians/second |
| `publish_jog(velocities)` | Latest-input data packets after jog initialization |
| `reset()` | This registered arm's saved reset pose |
| `wait(request_id)` | Require measured completion, not just acceptance |
| `state()` | Read state and execution history |
| `hold()` | End the current action, retain the session |
| `stop()` | Close and release the session |

Target/sequence/reset accept `request_id=` for stable correlation. Command methods
return that ID after acceptance. Context managers renew sessions every two seconds
and attempt stop before disconnect. Hold before changing action types. If renewal
or transport fails, new inputs are blocked; there is no automatic replay.

`OutcomeUnknown.request_id` identifies an uncertain command. Inspect the original
execution in `(await robot.state())["executions"]` when state is reachable. Avoid automatic retries. A transport failure may also leave
Stop unconfirmed; the SDK raises instead of claiming the arm stopped. A powered
robot requires an attended hardware stop procedure if communications are lost.

## Development and release

```bash
python -m pip install -e '.[test]'
pytest -q
python -m build
```

Tests use isolated HTTP/LiveKit doubles and do not qualify physical movement.
Backend tests separately exercise OAuth and admission. Live end-to-end simulation
and attended physical testing must be reported separately. See [release instructions](docs/releasing.md) for GitHub-to-PyPI trusted publishing.
Publishing requires the World Compute PyPI owner to register the publisher first.
