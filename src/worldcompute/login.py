"""Public OAuth client with device authorization and optional loopback PKCE."""
import asyncio
import base64
import hashlib
import secrets
import time
import webbrowser
from urllib.parse import urlencode, urlparse, parse_qs
import httpx
from .session import ControlsError

CLIENT_ID = 'world-compute-python'
REDIRECT = 'http://127.0.0.1:8765/callback'
_DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code'


def _website_endpoint(value: str, issuer: str, origin: str) -> str:
    """Validate an OAuth URL against the issuer and configured website hosts.

    Args:
        value: URL supplied by OAuth discovery.
        issuer: Authorization server issuer from protected resource metadata.
        origin: Configured World Compute website origin.

    Returns:
        The validated URL.

    Raises:
        ControlsError: The URL belongs to neither trusted HTTPS host.
    """
    if not isinstance(value, str):
        raise ControlsError('Authorization server advertised an invalid website URL')
    parsed = urlparse(value)
    allowed_hosts = {urlparse(issuer).netloc, urlparse(origin).netloc}
    if (parsed.scheme != 'https' or parsed.netloc not in allowed_hosts or
            parsed.username or parsed.password or parsed.fragment or not parsed.path.startswith('/oauth/')):
        raise ControlsError('Authorization server advertised an invalid website URL')
    return value


async def _wait(seconds: float) -> None:
    """Wait between device token polls.

    Args:
        seconds: Minimum wait requested by the authorization server.
    """
    await asyncio.sleep(seconds)


async def authorize_device(http: httpx.AsyncClient, origin: str, *, physical: bool = False,
                           open_browser: bool = True, timeout: float = 600) -> dict:
    """Sign in through the website without opening a local network listener.

    Args:
        http: HTTP client configured for the World Compute website.
        origin: World Compute website origin.
        physical: Request the robot-control scope when true.
        open_browser: Open the website verification link on this computer.
        timeout: Maximum seconds to wait for website sign-in.

    Returns:
        OAuth tokens with the protected resource recorded for the SDK.

    Raises:
        ControlsError: The authorization request fails, is denied, or expires.
    """
    metadata = await http.get('/.well-known/oauth-protected-resource/mcp')
    metadata.raise_for_status()
    resource_metadata = metadata.json()
    resource = resource_metadata['resource']
    discovery = await http.get('/.well-known/oauth-authorization-server/oauth')
    discovery.raise_for_status()
    authorization = discovery.json()
    issuer = authorization.get('issuer')
    if (not isinstance(issuer, str) or issuer not in resource_metadata.get('authorization_servers', []) or
            urlparse(issuer).scheme != 'https'):
        raise ControlsError('Authorization server does not match World Compute metadata')
    endpoint = _website_endpoint(authorization['device_authorization_endpoint'], issuer, origin)
    token_endpoint = _website_endpoint(authorization['token_endpoint'], issuer, origin)
    response = await http.post(endpoint, data={'client_id': CLIENT_ID,
        'scope': 'robot:read simulator:control offline_access'+(' robot:control' if physical else ''),
        'resource': resource})
    if response.status_code != 200:
        raise ControlsError('Device sign-in is unavailable; try again later')
    device = response.json()
    device_code = device.get('device_code')
    user_code = device.get('user_code')
    verification_uri = _website_endpoint(device.get('verification_uri', ''), issuer, origin)
    browser_uri = _website_endpoint(device.get('verification_uri_complete', verification_uri), issuer, origin)
    if not isinstance(device_code, str) or not device_code or not isinstance(user_code, str) or not user_code:
        raise ControlsError('Authorization server returned an invalid device code')
    try:
        expires_in = int(device['expires_in'])
        interval = max(5, int(device.get('interval', 5)))
    except (KeyError, TypeError, ValueError) as error:
        raise ControlsError('Authorization server returned invalid device timing') from error
    if expires_in <= 0 or interval > 300:
        raise ControlsError('Authorization server returned invalid device timing')
    deadline = time.monotonic() + min(timeout, expires_in)
    print('Sign in to World Compute:', verification_uri)
    print('Enter this code:', user_code)
    if open_browser:
        webbrowser.open(browser_uri)
    while time.monotonic() < deadline:
        await _wait(min(interval, max(0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            break
        try:
            token = await http.post(token_endpoint, data={'grant_type': _DEVICE_GRANT,
                'client_id': CLIENT_ID, 'device_code': device_code, 'resource': resource})
        except httpx.TimeoutException:
            interval = min(interval * 2, 300)
            continue
        except httpx.RequestError as error:
            raise ControlsError('Cannot reach World Compute to finish sign-in') from error
        if token.status_code == 200:
            try:
                tokens = token.json()
            except ValueError as error:
                raise ControlsError('World Compute returned invalid sign-in tokens') from error
            if not isinstance(tokens, dict) or not isinstance(tokens.get('access_token'), str):
                raise ControlsError('World Compute returned invalid sign-in tokens')
            tokens['_resource'] = resource
            return tokens
        try:
            status = token.json().get('error')
        except ValueError:
            status = None
        if status == 'authorization_pending':
            continue
        if status == 'slow_down':
            interval = min(interval + 5, 300)
            continue
        if status == 'access_denied':
            raise ControlsError('World Compute sign-in was canceled')
        if status == 'expired_token':
            raise ControlsError('Sign-in code expired; start again')
        raise ControlsError('World Compute could not complete device sign-in')
    raise ControlsError('Sign-in timed out; start again for a new code')


async def authorize_loopback(http, origin, *, physical=False, open_browser=True, timeout=600):
    """Use the existing PKCE loopback callback on a desktop computer.

    Args:
        http: HTTP client configured for the World Compute website.
        origin: World Compute website origin.
        physical: Request the robot-control scope when true.
        open_browser: Open the website authorization link.
        timeout: Maximum seconds to wait for the callback.

    Returns:
        OAuth tokens with the protected resource recorded for the SDK.
    """
    metadata = await http.get('/.well-known/oauth-protected-resource/mcp')
    metadata.raise_for_status()
    resource = metadata.json()['resource']
    discovery = await http.get('/.well-known/oauth-authorization-server/oauth')
    discovery.raise_for_status()
    authorization_server = discovery.json()
    issuer = authorization_server['issuer']
    authorization_endpoint = authorization_server['authorization_endpoint']
    parsed_endpoint = urlparse(authorization_endpoint)
    if (parsed_endpoint.scheme != 'https' or not parsed_endpoint.netloc or
            parsed_endpoint.username or parsed_endpoint.password or parsed_endpoint.fragment):
        raise ControlsError('Authorization server advertised an invalid sign-in URL')
    verifier = secrets.token_urlsafe(48)
    state = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b'=').decode()
    future = asyncio.get_running_loop().create_future()

    async def callback(reader, writer):
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            parts = line.decode('ascii').split()
            target = urlparse(parts[1]) if len(parts) == 3 and parts[0] == 'GET' else None
            query = parse_qs(target.query) if target else {}
            valid = (target and target.path == '/callback' and query.get('state') == [state]
                     and query.get('iss') == [issuer])
            code = query.get('code', [])
            if valid and len(code) == 1 and not future.done():
                future.set_result(code[0])
                status, message = '200 OK', 'Thanks for signing in to World Compute. You can return to your terminal.'
            else:
                if valid and query.get('error') and not future.done():
                    future.set_exception(ControlsError('Authorization denied'))
                status, message = '400 Bad Request', 'Invalid or denied authorization.'
            body = message.encode()
            writer.write(f'HTTP/1.1 {status}\r\nContent-Type: text/plain\r\nCache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode()+body)
            await writer.drain()
        except (ValueError, UnicodeError, asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(callback, '127.0.0.1', urlparse(REDIRECT).port, limit=8192)
    # The advertised browser endpoint can use a different host from the token issuer.
    # Its interaction cookie must stay on the website host through account sign-in.
    url = authorization_endpoint+('&' if parsed_endpoint.query else '?')+urlencode({'client_id':CLIENT_ID, 'response_type':'code',
        'redirect_uri':REDIRECT, 'scope':'robot:read simulator:control offline_access'+(' robot:control' if physical else ''),
        'resource':resource, 'state':state, 'code_challenge':challenge, 'code_challenge_method':'S256'})
    try:
        print('Sign in to World Compute:', url)
        if open_browser:
            webbrowser.open(url)
        async with server:
            try:
                code = await asyncio.wait_for(future, timeout)
            except asyncio.TimeoutError as error:
                raise ControlsError('Login timed out; rerun the quickstart for a fresh sign-in page') from error
        response = await http.post('/oauth/token', data={'grant_type':'authorization_code',
            'client_id':CLIENT_ID,'redirect_uri':REDIRECT,'code':code,
            'code_verifier':verifier,'resource':resource})
        if response.status_code != 200:
            raise ControlsError('Authorization exchange failed; start login again')
        tokens = response.json()
        tokens['_resource'] = resource
        return tokens
    finally:
        server.close()
        await server.wait_closed()


async def authorize(http, origin, *, physical=False, open_browser=True, timeout=600, method='device'):
    """Authorize the SDK using device login by default.

    Args:
        http: HTTP client configured for the World Compute website.
        origin: World Compute website origin.
        physical: Request the robot-control scope when true.
        open_browser: Open the website when true; otherwise print the link.
        timeout: Maximum seconds to wait for sign-in.
        method: ``device`` (default) or ``loopback``.

    Returns:
        OAuth tokens with the protected resource recorded for the SDK.

    Raises:
        ValueError: The login method is unknown.
    """
    if method == 'device':
        return await authorize_device(http, origin, physical=physical, open_browser=open_browser, timeout=timeout)
    if method == 'loopback':
        return await authorize_loopback(http, origin, physical=physical, open_browser=open_browser, timeout=timeout)
    raise ValueError('method must be device or loopback')
