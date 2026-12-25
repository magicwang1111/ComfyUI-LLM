import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from _loader import import_module

service = import_module('orchestration.service')
local_tasks = import_module('orchestration.local_tasks')
manager = Path(__file__).resolve().parents[2] / 'ComfyUI-Account-Manager'


@unittest.skipUnless(manager.is_dir(), 'Account Manager checkout required')
class LocalTasks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = self.root / 'queue.db'
        self.users = self.root / 'accounts.json'
        self.users.write_text(json.dumps({'a': {'username': 'alice', 'token_version': 4}}))
        self.config = dict(agent_tasks_db=str(self.db), users_db=str(self.users), agent_concurrency=1,
                           secret_key_env='TEST_LOCAL_AGENT_KEY')
        self.url = 'http://127.0.0.1:8180'
        with patch.dict(os.environ, TEST_LOCAL_AGENT_KEY='x' * 48):
            with self.assertRaises(FileNotFoundError):
                local_tasks.open_tasks(manager, self.config, self.url)
            self.db.touch()
            self.routes = local_tasks.open_tasks(manager, self.config, self.url)
        self.store = self.routes.store
        self.client = AsyncMock()
        self.agent = service.AgentService(self.url, None, self.client, local=self.routes)

    async def test_report_local_store(self):
        self.store.create('a', '1', {'private': 'never-in-metrics'})
        with patch.dict(os.environ, AM_MONITOR_DIR=str(self.root)):
            with patch.object(service.asyncio, 'sleep', side_effect=asyncio.CancelledError):
                with self.assertRaises(asyncio.CancelledError):
                    await service.report_metrics(manager, 8195)
        text = (self.root/'agent-sqlite.json').read_text()
        self.assertNotIn('never-in-metrics', text)
        self.assertEqual(json.loads(text)['port'], 8195)
        self.assertIn('agent_tasks.create', json.loads(text)['sqlite'])

    async def test_offline_ingress_two_renewals_and_delivery(self):
        self.store.create('a', '1', {'job_dir': str(self.root)})
        self.store.create('a', '2', {})
        task = await self.agent.claim()
        token = task['environment']['COMFY_TASK_TOKEN']
        claims = self.routes.sessions.jwt_auth.decode_access_token(token)
        self.assertEqual((claims['am_agent'], claims['am_lease'], claims['id'], claims['token_version']),
                         (task['id'], task['lease'], 'a', 4))
        for delta in (75, 150):
            with patch('time.time', return_value=task['updated'] + delta):
                await self.agent.update(task, events=[{'event': 'progress'}])
                self.assertIsNone(await self.agent.claim())
                self.assertGreater(self.store.get(task['id'])['lease_until'], task['updated'] + delta + 85)
        raw = {'text': 'done', 'route': {}, 'artifacts': []}
        with patch.object(service, 'load_config', return_value={}), \
                patch.object(service, 'resolve_runtime_config', return_value={'timeout': 600}), \
                patch.object(service, 'AgentWorkerClient') as worker, \
                patch.object(service, 'deliver', new=AsyncMock(return_value=raw)):
            worker.return_value.run = AsyncMock(return_value=raw)
            await self.agent.execute(task)
            worker.return_value.run.assert_awaited_once()
        saved = self.store.get(task['id'])
        self.assertEqual((saved['state'], saved['checkpoint'], saved['result']), ('completed', raw, raw))
        self.assertEqual(len(self.store.events(task['id'], 0)), 2)
        with self.assertRaises(ValueError):
            await self.agent.update(task)
        self.client.post.assert_not_called()

    async def test_cancel_and_missing_owner(self):
        self.store.create('a', '1', {})
        task = await self.agent.claim()
        self.store.cancel(task['id'], 'a')
        self.assertEqual((await self.agent.update(task))['state'], 'cancel_requested')
        await self.agent.update(task, state='cancelled')
        orphan = self.store.create('removed', '2', {})
        with self.assertRaises(ValueError):
            await self.agent.claim()
        self.assertEqual(self.store.get(orphan['id'])['state'], 'recovery_required')
        self.client.post.assert_not_called()

    async def test_db_wait_does_not_block_loop(self):
        import threading
        loop = asyncio.get_running_loop()
        signal = threading.Event()
        def slow_claim():
            loop.call_soon_threadsafe(signal.set)
            self.assertTrue(signal.wait(2))
        with patch.object(self.routes, 'claim', slow_claim):
            await self.agent.claim()

    async def test_worker_uses_real_scoped_endpoint_without_a_live_ingress(self):
        import importlib
        from aiohttp import ClientSession
        scheduler = importlib.import_module('_agent_account_manager_utils.scheduler_store')
        history = importlib.import_module('_agent_account_manager_utils.history_store')
        scheduler.SchedulerStore(self.root / 'scheduler')
        records = history.HistoryStore(self.root / 'history')
        self.config.update(scheduler_db=str(self.root / 'scheduler'), history_db=str(self.root / 'history'),
                           agent_output_directory=str(self.root), agent_ingress_ports=[8181, 8182])
        self.agent.gateway = local_tasks.open_gateway(manager, self.config, self.routes, self.url)
        self.store.create('a', '1', {'job_dir': str(self.root)})
        task = await self.agent.claim()
        child, _ = self.store.reserve_child(task['id'], 'key', 'fingerprint')
        pid = child['prompt_id']
        folder = self.root / '2026-12-25' / 'alice'
        folder.mkdir(parents=True)
        (folder / 'video.mp4').write_bytes(b'shared-video')
        asset = dict(type='output', subfolder='2026-12-25/alice', filename='video.mp4')
        records.save(pid, dict(user_id='a', outputs={'77': {'images': [asset]}}), 5)
        raw = {'text': 'done', 'route': {}, 'artifacts': []}

        async def work(*args, task_environment, **kwargs):
            url = task_environment['COMFY_TASK_BASE_URL']
            self.assertNotEqual(url, self.url)
            headers = {'Authorization': 'Bearer ' + task_environment['COMFY_TASK_TOKEN']}
            async with ClientSession(headers=headers) as client:
                async with client.get(url + '/history/' + pid) as response:
                    self.assertEqual((await response.json())[pid]['outputs']['77']['images'][0], asset)
                async with client.get(url + '/view', params=asset) as response:
                    self.assertEqual(await response.read(), b'shared-video')
                async with client.get(url + '/history/unrelated') as response:
                    self.assertEqual(response.status, 403)
            return raw

        with patch.object(service, 'load_config', return_value={}), \
                patch.object(service, 'resolve_runtime_config', return_value={'timeout': 600}), \
                patch.object(service, 'AgentWorkerClient') as worker, \
                patch.object(service, 'deliver', new=AsyncMock(return_value=raw)):
            worker.return_value.run = work
            await self.agent.execute(task)
        saved = self.store.get(task['id'])
        self.assertEqual(saved['state'], 'completed', saved['error'])
