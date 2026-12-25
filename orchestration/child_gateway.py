"""Lease-scoped loopback endpoints for Agent child workflows."""
import asyncio
import hmac
import json
import logging
import random
import sqlite3
import time
from contextlib import asynccontextmanager

from aiohttp import ClientConnectorError, ClientError, ClientSession, ClientTimeout, DummyCookieJar, web
from jwt import InvalidTokenError


LOG = logging.getLogger('agent-service')


class ChildGateway:
    def __init__(self, children, ports, stale_seconds, *, probe_timeout=1.5, wait_seconds=150):
        self.children = children
        self.ports = frozenset(ports)
        if not self.ports or any(type(p) is not int or not 1 <= p <= 65535 for p in self.ports):
            raise ValueError('Invalid agent_ingress_ports')
        self.stale_seconds = max(1, int(stale_seconds))
        self.probe_timeout = probe_timeout
        self.wait_seconds = wait_seconds

    @asynccontextmanager
    async def endpoint(self, token):
        async with ClientSession(cookie_jar=DummyCookieJar(), trust_env=False) as client:
            async def handle(request):
                if not hmac.compare_digest(request.headers.get('Authorization', '').encode(),
                                           ('Bearer ' + token).encode()):
                    raise web.HTTPUnauthorized()
                try:
                    return await self.dispatch(request, client, token)
                except (PermissionError, InvalidTokenError, KeyError):
                    raise web.HTTPForbidden()
                except ValueError:
                    raise web.HTTPConflict(reason='Invalid child request or conflicting submission key')
                except sqlite3.Error:
                    raise web.HTTPServiceUnavailable(reason='Shared child store unavailable')

            app = web.Application(client_max_size=100 * 1024**2)
            for method, path in [('POST', '/prompt'), ('POST', '/upload/image'), ('GET', '/object_info'),
                                 ('GET', '/history/{pid}'), ('GET', '/view')]:
                app.router.add_route(method, path, handle)
            runner = web.AppRunner(app, access_log=None, handler_cancellation=True, shutdown_timeout=2)
            await runner.setup()
            try:
                await web.TCPSite(runner, '127.0.0.1', 0).start()
                yield 'http://127.0.0.1:%d' % runner.addresses[0][1]
            finally:
                await runner.cleanup()

    async def dispatch(self, request, client, token):
        task = await asyncio.to_thread(self.children.authorize, token)
        if 'pid' in request.match_info:
            result = await asyncio.to_thread(self.children.result, task, request.match_info['pid'])
            return web.json_response(result)
        if (request.path == '/view' and request.query.get('type', 'output') == 'output'
                and set(request.query) <= {'type', 'subfolder', 'filename'}):
            path = await asyncio.to_thread(self.children.output_file, task, request.query.get('subfolder', ''),
                                           request.query.get('filename', ''))
            if path:
                return web.FileResponse(path)
        body = await request.read() if request.method == 'POST' else None
        payload = None
        if request.path == '/prompt':
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise web.HTTPBadRequest()
        return await self.forward(request, client, token, body, payload)

    async def receipt(self, task, payload):
        saved = await asyncio.to_thread(self.children.receipt, task, payload)
        # A reservation can become visible just before the scheduler commits.
        for _ in range(10):
            if not (saved and saved['status'] == 409 and isinstance(saved['body'], dict)
                    and saved['body'].get('error') == 'Submission outcome unknown'):
                break
            await asyncio.sleep(.5)
            saved = await asyncio.to_thread(self.children.receipt, task, payload)
        if saved:
            return web.json_response(saved['body'], status=saved['status'])

    async def forward(self, request, client, token, body, payload):
        wait = min(70, self.wait_seconds) if request.path == '/view' else self.wait_seconds
        deadline = time.monotonic() + wait
        headers = {'Authorization': 'Bearer ' + token}
        if body is not None:
            headers['Content-Type'] = request.headers['Content-Type']
        while True:
            task = await asyncio.to_thread(self.children.authorize, token)
            if payload is not None:
                saved = await self.receipt(task, payload)
                if saved is not None:
                    return saved
            ports = await asyncio.to_thread(self.children.scheduler.candidates, self.ports, self.stale_seconds)
            random.shuffle(ports)
            for port in ports:
                if time.monotonic() >= deadline:
                    break
                base = f'http://127.0.0.1:{port}'
                try:
                    async with client.get(base + '/login', timeout=ClientTimeout(total=self.probe_timeout),
                                          allow_redirects=False) as ping:
                        if ping.status != 200:
                            continue
                except (ClientError, asyncio.TimeoutError):
                    continue
                task = await asyncio.to_thread(self.children.authorize, token)
                if payload is not None:
                    saved = await self.receipt(task, payload)
                    if saved is not None:
                        return saved
                try:
                    seconds = {'/view': 90, '/upload/image': 45}.get(request.path, 15)
                    timeout = ClientTimeout(total=seconds, connect=2)
                    async with client.request(request.method, base + request.path, params=request.query,
                                              data=body, headers=headers, allow_redirects=False,
                                              timeout=timeout) as response:
                        if response.status < 500 and not 300 <= response.status < 400:
                            if request.path == '/view' and response.status == 200:
                                out = web.StreamResponse(headers={'Content-Type': response.content_type})
                                await out.prepare(request)
                                try:
                                    async for chunk in response.content.iter_chunked(256 * 1024):
                                        await out.write(chunk)
                                except (ClientError, asyncio.TimeoutError):
                                    request.transport.close()
                                    raise asyncio.CancelledError()
                                return out
                            return web.Response(body=await response.read(), status=response.status,
                                                content_type=response.content_type)
                except ClientConnectorError:
                    continue
                except (ClientError, asyncio.TimeoutError):
                    pass
                LOG.warning('Child %s lost response from port %d', request.path, port)
                # Upload names are assigned by ComfyUI. Never repeat an ambiguous upload.
                if request.path == '/upload/image':
                    raise web.HTTPBadGateway(reason='Upload outcome unknown')
                # A second ingress must use the exact same body and reservation key.
                if payload is not None:
                    saved = await self.receipt(task, payload)
                    if saved is not None:
                        return saved
            if time.monotonic() >= deadline:
                raise web.HTTPServiceUnavailable(reason='No available ComfyUI ingress')
            await asyncio.sleep(min(2, max(0, deadline - time.monotonic())))
