"""Standalone HTTP admission and LiveKit transport; never direct motor access."""
import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse
import httpx
from .session import RobotSession, ControlsError


_DEFAULT_BROKER_URL = 'https://world-compute-orchestrator.vercel.app'


class WorldCompute:
    def __init__(self, *, base_url='https://worldcompute.org', broker_url=None,
                 access_token=None, http=None, broker_http=None, room_factory=None):
        broker_url = broker_url or os.environ.get('WC_BROKER_URL', _DEFAULT_BROKER_URL)
        url = urlparse(base_url)
        if url.scheme != 'https' or url.username or url.password or url.query or url.fragment or url.path not in ('', '/'):
            raise ValueError('base_url must be an HTTPS origin')
        broker = urlparse(broker_url)
        if (broker.scheme != 'https' or not broker.hostname or broker.username or broker.password
                or broker.query or broker.fragment or broker.path not in ('', '/')):
            raise ValueError('broker_url must be an HTTPS origin')
        self.base_url = base_url.rstrip('/')
        self.broker_url = broker_url.rstrip('/')
        self.access_token = access_token or os.environ.get('WC_ACCESS_TOKEN')
        self._refresh_token = None
        self._resource = self.base_url + "/mcp"
        self._expires = 0
        self._refresh_lock = asyncio.Lock()
        self.http = http or httpx.AsyncClient(base_url=self.base_url, timeout=10, follow_redirects=False)
        self._owns_http = http is None
        self.broker_http = broker_http or httpx.AsyncClient(base_url=self.broker_url, timeout=10,
                                                            follow_redirects=False)
        self._owns_broker_http = broker_http is None
        self.room_factory = room_factory

    async def login(self, *, physical=False, open_browser=True, method='device'):
        """Sign in with a browser code, or use the optional loopback method.

        Args:
            physical: Request access to a physical robot when true.
            open_browser: Open the verification page on this computer.
            method: ``device`` by default, or ``loopback`` for desktop PKCE.

        Returns:
            This client with in-memory OAuth tokens.
        """
        from .login import authorize
        tokens = await authorize(self.http, self.base_url, physical=physical,
                                 open_browser=open_browser, method=method)
        self._set_tokens(tokens)
        return self

    def _set_tokens(self, tokens):
        self.access_token = tokens['access_token']
        self._resource = tokens.get('_resource', self._resource)
        self._refresh_token = tokens.get('refresh_token', self._refresh_token)
        self._expires = time.monotonic() + tokens.get('expires_in', 900)

    async def _credentials(self):
        async with self._refresh_lock:
            if self._refresh_token and time.monotonic() >= self._expires - 60:
                response = await self.http.post('/oauth/token', data={
                    'grant_type':'refresh_token', 'refresh_token':self._refresh_token,
                    'client_id':'world-compute-python', 'resource':self._resource})
                if response.status_code != 200:
                    raise ControlsError('Login expired; authenticate again')
                self._set_tokens(response.json())
        if not self.access_token:
            raise ControlsError('Call await wc.login() or provide WC_ACCESS_TOKEN')
        return {'Authorization':'Bearer '+self.access_token}

    async def _request(self, method, path, body=None):
        response = await self.http.request(method, path, headers=await self._credentials(), json=body)
        if not response.is_success:
            raise ControlsError(f'World Compute HTTP {response.status_code}: request rejected; do not replay motion automatically')
        return response.json()

    async def robots(self):
        return (await self._request('GET', '/api/sdk/v1/robots'))['robots']

    async def _broker_request(self, method, path, body=None):
        response = await self.broker_http.request(method, path, headers=await self._credentials(), json=body)
        if not response.is_success:
            code = response.json().get('error', 'request_rejected') if response.headers.get('content-type', '').startswith('application/json') else 'request_rejected'
            raise ControlsError(f'Cell broker rejected request ({response.status_code}: {code})')
        return response.json()

    async def cells(self):
        """List cells granted to the current World Compute account."""
        return (await self._broker_request('GET', '/v1/cells'))['cells']

    @asynccontextmanager
    async def cell(self, cell_id, *, access='observe'):
        """Join one broker cell room and expose its caller-bound control API.

        Args:
            cell_id: Enrolled cell identifier.
            access: ``observe`` or ``control``. Control requires login with
                ``physical=True`` and a control grant for this cell.
        """
        from urllib.parse import quote
        from .cell import CellSession

        if access not in ('observe', 'control'):
            raise ValueError('access must be observe or control')
        if not isinstance(cell_id, str) or not cell_id:
            raise ValueError('cell_id must be a nonempty string')
        if self.room_factory is None:
            from livekit import rtc
            room = rtc.Room()
        else:
            room = self.room_factory()
        session = None
        try:
            grant = await self._broker_request('POST', '/v1/cells/'+quote(cell_id,safe='')+'/access',
                                               {'access': access})
            if grant.get('cell_id') != cell_id or grant.get('access') != access:
                raise ControlsError('Cell broker returned an unexpected grant')
            credentials = grant['livekit']
            await room.connect(credentials['url'], credentials['token'])
            station = 'wc-cell-' + cell_id
            deadline = time.monotonic() + 10
            while station not in room.remote_participants:
                if time.monotonic() >= deadline:
                    raise ControlsError('Cell did not join the LiveKit room')
                await asyncio.sleep(.1)
            session = CellSession(room.local_participant, station, grant)
            if hasattr(room, 'on'):
                room.on('disconnected', lambda *args: setattr(session, 'failure',
                                                              ControlsError('LiveKit disconnected')))
            if access == 'control':
                await session.claim()
            try:
                yield session
            except BaseException:
                try:
                    await session.close()
                except Exception:
                    # Preserve the original failure. Disconnecting the room
                    # still triggers the gateway's owner cleanup.
                    pass
                raise
            else:
                await session.close()
        finally:
            await room.disconnect()

    @asynccontextmanager
    async def robot(self, robot_id, *, mode='simulation'):
        from uuid import uuid4
        from urllib.parse import quote
        if mode not in ('simulation', 'physical'):
            raise ValueError('mode must be simulation or physical')
        if self.room_factory is None:
            from livekit import rtc
            room = rtc.Room()
        else:
            room = self.room_factory()
        session = None
        try:
            live = await self._request('POST', '/api/sdk/v1/live-token', {})
            await room.connect(live['url'], live['token'])
            # The production station joins on demand. Wait before requesting its
            # ten-second admission ticket; never retry an uncertain command.
            station = live.get('station', 'canary:station')
            deadline = time.monotonic() + 30
            while station not in room.remote_participants:
                if time.monotonic() >= deadline:
                    raise ControlsError('Station did not join LiveKit within 30 seconds')
                await asyncio.sleep(.1)
            admission = await self._request('POST', '/api/sdk/v1/robots/'+quote(robot_id,safe='')+'/sessions', {
                'request_id':str(uuid4()), 'mode':mode, 'identity':live['identity'], 'binding':live['binding']})
            created = json.loads(await room.local_participant.perform_rpc(
                destination_identity=admission['station'], method='wc.controls.v1',
                payload=json.dumps({'ticket':admission['ticket']}), response_timeout=5))
            if created['status'] not in (200,201):
                raise ControlsError('Session creation rejected')
            body = created['body']
            if body['robot_id'] != robot_id or body['mode'] != mode:
                raise ControlsError('Session identity mismatch; command not sent')
            session = RobotSession(room.local_participant, admission['station'], body, created.get('server_time'))
            # Prevent continued input after disconnect; never reconnect/replay automatically.
            if hasattr(room, 'on'):
                room.on('disconnected', lambda *args: setattr(session, 'failure', ControlsError('LiveKit disconnected')))
            async with session:
                yield session
        finally:
            await room.disconnect()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        if self._owns_http:
            await self.http.aclose()
        if self._owns_broker_http:
            await self.broker_http.aclose()
