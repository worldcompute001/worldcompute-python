import asyncio
import hashlib
import base64
import socket
from urllib.parse import urlparse, parse_qs, urlencode
import httpx
from worldcompute import login
from worldcompute.login import authorize
from worldcompute.session import ControlsError
import pytest


@pytest.mark.asyncio
async def test_device_login_default_without_local_listener(monkeypatch, capsys):
    polls = []
    waits = []
    browser = []

    async def no_listener(*args, **kwargs):
        raise AssertionError('Device login must not bind a local listener')

    async def wait(seconds):
        waits.append(seconds)

    def exchange(req):
        if req.url.path == '/.well-known/oauth-protected-resource/mcp':
            return httpx.Response(200, json={'resource': 'https://issuer.test/mcp',
                                             'authorization_servers': ['https://issuer.test/oauth']})
        if req.url.path == '/.well-known/oauth-authorization-server/oauth':
            return httpx.Response(200, json={
                'issuer': 'https://issuer.test/oauth',
                'device_authorization_endpoint': 'https://wc.test/oauth/device/auth',
                'token_endpoint': 'https://wc.test/oauth/token'})
        data = parse_qs(req.content.decode())
        if req.url.path == '/oauth/device/auth':
            assert data['scope'] == ['robot:read simulator:control offline_access robot:control']
            return httpx.Response(200, json={
                'device_code': 'secret-code', 'user_code': 'ABCD-EFGH',
                'verification_uri': 'https://wc.test/oauth/device',
                'verification_uri_complete': 'https://wc.test/oauth/device?user_code=ABCD-EFGH',
                'expires_in': 600, 'interval': 5})
        assert req.url.path == '/oauth/token'
        assert data['device_code'] == ['secret-code']
        assert data['grant_type'] == ['urn:ietf:params:oauth:grant-type:device_code']
        polls.append(data)
        if len(polls) == 1:
            return httpx.Response(400, json={'error': 'authorization_pending'})
        if len(polls) == 2:
            return httpx.Response(400, json={'error': 'slow_down'})
        return httpx.Response(200, json={'access_token': 'token', 'refresh_token': 'refresh'})

    monkeypatch.setattr(asyncio, 'start_server', no_listener)
    monkeypatch.setattr(login, '_wait', wait)
    monkeypatch.setattr('webbrowser.open', browser.append)
    async with httpx.AsyncClient(base_url='https://wc.test', transport=httpx.MockTransport(exchange)) as http:
        result = await authorize(http, 'https://wc.test', physical=True)
    assert result['access_token'] == 'token'
    assert result['_resource'] == 'https://issuer.test/mcp'
    assert len(polls) == 3
    assert waits == [5, 5, 10]
    assert browser == ['https://wc.test/oauth/device?user_code=ABCD-EFGH']
    assert 'ABCD-EFGH' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_device_login_denied(monkeypatch):
    async def wait(seconds):
        pass

    def exchange(req):
        if req.url.path == '/.well-known/oauth-protected-resource/mcp':
            return httpx.Response(200, json={'resource': 'https://issuer.test/mcp',
                                             'authorization_servers': ['https://issuer.test/oauth']})
        if req.url.path == '/.well-known/oauth-authorization-server/oauth':
            return httpx.Response(200, json={
                'issuer': 'https://issuer.test/oauth',
                'device_authorization_endpoint': 'https://issuer.test/oauth/device/auth',
                'token_endpoint': 'https://issuer.test/oauth/token'})
        if req.url.path == '/oauth/device/auth':
            return httpx.Response(200, json={
                'device_code': 'secret-code', 'user_code': 'ABCD-EFGH',
                'verification_uri': 'https://issuer.test/oauth/device',
                'expires_in': 600})
        return httpx.Response(400, json={'error': 'access_denied'})

    monkeypatch.setattr(login, '_wait', wait)
    async with httpx.AsyncClient(base_url='https://wc.test', transport=httpx.MockTransport(exchange)) as http:
        with pytest.raises(ControlsError, match='canceled'):
            await authorize(http, 'https://wc.test', open_browser=False)


def test_device_endpoint_rejects_foreign_host():
    with pytest.raises(ControlsError, match='invalid website URL'):
        login._website_endpoint('https://attacker.test/oauth/device', 'https://issuer.test/oauth', 'https://wc.test')

async def test_login_checks_callback_state_and_pkce(monkeypatch):
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        callback_port = listener.getsockname()[1]
    callback_url = f'http://127.0.0.1:{callback_port}/callback'
    monkeypatch.setattr(login, 'REDIRECT', callback_url)
    urls=[];monkeypatch.setattr('webbrowser.open',lambda url:urls.append(url))
    observed={}
    def exchange(req):
        if req.method == "GET":
            return httpx.Response(200,json={"resource":"https://issuer.test/mcp","issuer":"https://issuer.test/oauth","authorization_endpoint":"https://wc.test/oauth/auth"})
        data=parse_qs(req.content.decode());observed.update(data)
        return httpx.Response(200,json={'access_token':'token','refresh_token':'refresh','expires_in':900})
    async with httpx.AsyncClient(base_url='https://wc.test',transport=httpx.MockTransport(exchange)) as http:
        task=asyncio.create_task(authorize(http,'https://wc.test',timeout=5,method='loopback'))
        try:
            for _ in range(50):
                if urls:break
                await asyncio.sleep(.01)
            assert urls[0].startswith('https://wc.test/oauth/auth?')
            query=parse_qs(urlparse(urls[0]).query)
            assert query['client_id']==['world-compute-python']
            assert 'robot:control' not in query['scope'][0]
            async with httpx.AsyncClient(trust_env=False) as callback:
                bad=await callback.get(callback_url,params={'state':'wrong','iss':'https://issuer.test/oauth','code':'bad'})
                assert bad.status_code==400;assert not task.done()
                ok=await callback.get(callback_url,params={'state':query['state'][0],'iss':'https://issuer.test/oauth','code':'good'})
                assert ok.status_code==200
                assert 'Thanks for signing in to World Compute' in ok.text
            assert (await task)['access_token']=='token'
            challenge=base64.urlsafe_b64encode(hashlib.sha256(observed['code_verifier'][0].encode()).digest()).rstrip(b'=').decode()
            assert query['code_challenge']==[challenge]
            assert observed['resource']==['https://issuer.test/mcp'];assert observed['code']==['good'];assert 'client_secret' not in observed
        finally:
            if not task.done():
                task.cancel()
                try:await task
                except asyncio.CancelledError:pass
