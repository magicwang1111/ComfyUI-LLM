import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from _loader import import_module

module = import_module('orchestration.child_gateway')


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.child = Mock()
        self.child.receipt.return_value = None
        self.child.authorize.return_value = {'id': 'a'}
        self.ports = []
        self.child.scheduler.candidates.side_effect = lambda *_: self.ports.copy()
        self.client = ClientSession(headers={'Authorization': 'Bearer task'})
        self.addAsyncCleanup(self.client.close)
        self.order = patch.object(module.random, 'shuffle', lambda ports: None)
        self.order.start()
        self.addCleanup(self.order.stop)
        self.submits = 0
        self.intent = {'prompt': {}, 'client_id': 'same'}

    async def server(self, *, stall=False, lose=False, upload=False):
        async def ping(request):
            self.assertNotIn('Authorization', request.headers)
            if stall:
                await asyncio.sleep(.5)
            return web.Response(text='login')

        async def accept(request):
            self.assertEqual(request.headers['Authorization'], 'Bearer task')
            self.submits += 1
            if upload:
                self.assertEqual(await request.read(), b'image')
                return web.Response(status=502)
            self.assertEqual(await request.json(), self.intent)
            if lose:
                self.child.receipt.return_value = {'status': 200, 'body': {'prompt_id': 'original'}}
                request.transport.close()
            return web.json_response({'prompt_id': 'fresh'})

        app = web.Application()
        app.router.add_get('/login', ping)
        app.router.add_post('/prompt', accept)
        app.router.add_post('/upload/image', accept)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.ports.append(server.port)

    async def endpoint(self, wait=1):
        gateway = module.ChildGateway(self.child, self.ports or [8180], 60, probe_timeout=.1, wait_seconds=wait)
        return await self.enterAsyncContext(gateway.endpoint('task'))

    async def test_stalled_first_port(self):
        await self.server(stall=True)
        await self.server()
        url = await self.endpoint()
        async with self.client.post(url + '/prompt', json=self.intent) as res:
            self.assertEqual(await res.json(), {'prompt_id': 'fresh'})
        self.assertEqual(self.submits, 1)

    async def test_lost_ack_uses_existing_id(self):
        await self.server(lose=True)
        await self.server()
        url = await self.endpoint()
        for _ in range(2):
            async with self.client.post(url + '/prompt', json=self.intent) as res:
                self.assertEqual(await res.json(), {'prompt_id': 'original'})
        self.assertEqual(self.submits, 1)

    async def test_unknown_upload_never_replayed(self):
        await self.server(upload=True)
        await self.server(upload=True)
        url = await self.endpoint()
        async with self.client.post(url + '/upload/image', data=b'image') as res:
            self.assertEqual(res.status, 502)
        self.assertEqual(self.submits, 1)

    async def test_no_instances_local_history_and_auth(self):
        self.child.result.return_value = {'pid': {'outputs': {}}}
        url = await self.endpoint(.05)
        async with self.client.get(url + '/history/pid') as res:
            self.assertEqual(await res.json(), self.child.result.return_value)
        async with self.client.get(url + '/history/pid', headers={'Authorization': 'Bearer wrong'}) as res:
            self.assertEqual(res.status, 401)
        async with self.client.get(url + '/queue') as res:
            self.assertEqual(res.status, 404)
        async with self.client.get(url + '/object_info') as res:
            self.assertEqual(res.status, 503)
        self.child.authorize.side_effect = PermissionError()
        async with self.client.get(url + '/history/pid') as res:
            self.assertEqual(res.status, 403)

    async def test_recovery_after_all_ports_were_offline(self):
        await self.server()
        self.child.scheduler.candidates.side_effect = [[], self.ports]
        url = await self.endpoint(4)
        async with self.client.post(url + '/prompt', json=self.intent) as res:
            self.assertEqual(await res.json(), {'prompt_id': 'fresh'})
        self.assertEqual(self.submits, 1)

    async def test_reserved_then_committed_never_reposts(self):
        await self.server()
        self.child.receipt.side_effect = [
            {'status': 409, 'body': {'error': 'Submission outcome unknown', 'prompt_id': 'pending'}},
            {'status': 200, 'body': {'prompt_id': 'pending'}},
        ]
        url = await self.endpoint()
        async with self.client.post(url + '/prompt', json=self.intent) as res:
            self.assertEqual(await res.json(), {'prompt_id': 'pending'})
        self.assertEqual(self.submits, 0)
