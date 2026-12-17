import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from agents.tool_context import ToolContext
from PIL import Image

from _loader import import_module
from test_image_tools import encoded_png

runtime = import_module('agent_runtime')
images = import_module('image_tools')
store = import_module('artifact_store')
service = import_module('orchestration.service')


class ImageCallTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / 'in.png'
        Image.new('RGB', (24, 20)).save(self.path)
        self.posts = []
        self.skill = SimpleNamespace(name='image-test', path=self.root, instructions='Edit images.')

        async def handler(request):
            if request.method == 'POST':
                self.posts.append(request)
            await asyncio.sleep(0)
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply(request)

        client = images.VapeurImageClient('secret-value', max_retries=4, transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.close)
        self.rt = runtime.AgentRuntime.__new__(runtime.AgentRuntime)
        self.rt.__dict__.update(registry=SimpleNamespace(get=lambda name: self.skill),
            artifact_store=store.LocalArtifactStore(self.root), image_client=client, events=[],
            image_model='gpt-image-2', mask_path=None, event_callback=None, model='gpt-6-astra',
            thinking_level='low', max_turns=2, hooks=None)
        self.pending = self.rt.artifact_store.job_dir / '.image-pending'
        self.tools = self.rt._tools(self.skill, [self.path])

    async def edit(self, name='out', index=1):
        tool = next(t for t in self.tools if t.name == 'edit_images')
        args = json.dumps(dict(image_indices=[index], prompt='private prompt', size='auto', n=1, output_name=name))
        context = ToolContext(None, tool_name=tool.name, tool_call_id=name, tool_arguments=args)
        return await tool.on_invoke_tool(context, args)

    def errors(self):
        return [e for e in self.rt.events if e['event'] == 'tool_error']

    async def test_timeout_blocks_changed_arguments_and_restart(self):
        self.reply = httpx.ReadTimeout('timeout')
        await self.edit()
        self.tools = self.rt._tools(self.skill, [self.path])
        await self.edit('changed')
        self.assertEqual(len(self.posts), 1)
        self.assertEqual([e['stage'] for e in self.errors()], ['submit', 'blocked'])
        self.assertTrue(self.errors()[0]['pending'])

    async def test_rejection_is_redacted_and_reaches_task(self):
        self.reply = lambda req: httpx.Response(400, json={'error': {'message':
            'rejected request ID 12345678-abc. secret-value https://private.test/a?token=abc private prompt'}})
        async def run(*args, **kwargs):
            await self.edit()
            return SimpleNamespace(final_output='Failed. Bearer hidden-token')
        decision = SimpleNamespace(skill_name=self.skill.name, mode='auto')
        with patch.object(self.rt, '_run_skill', run), self.assertRaisesRegex(ValueError, '400.*rejected') as exc:
            await self.rt.execute('edit', decision, [self.path])
        self.assertIn('Failed.', str(exc.exception))
        self.assertEqual(self.rt.events[-1]['event'], 'agent_final')
        failure, = self.errors()
        self.assertEqual(failure['request_id'], '12345678-abc')
        self.assertEqual(failure['http_status'], 400)
        self.assertTrue(set(failure) <= service.EVENT_KEYS)
        for value in ['private.test', 'secret-value', 'private prompt', 'hidden-token']:
            self.assertNotIn(value, str(exc.exception))
        self.assertFalse(self.pending.exists())

    async def test_decode_failure_preserves_request_id(self):
        self.reply = lambda req: httpx.Response(200, headers={'x-request-id': 'req-123'}, json={'data': []})
        await self.edit()
        self.assertEqual(self.errors()[0]['stage'], 'decode')
        marker, = self.pending.glob('*.json')
        self.assertEqual(json.loads(marker.read_text())['request_id'], 'req-123')
        await self.edit()
        self.assertEqual(len(self.posts), 1)

    async def test_download_failure_keeps_post_status(self):
        self.reply = lambda req: (httpx.Response(200, json={'data': [{'url': 'https://example.org/a?sig=value'}]})
                                  if req.method == 'POST' else httpx.Response(503))
        await self.edit()
        error, = self.errors()
        self.assertEqual((error['stage'], error['http_status']), ('download', 200))
        self.assertNotIn('sig=value', error['message'])
        self.assertTrue(error['pending'])

    async def test_save_failure_keeps_marker(self):
        self.reply = lambda req: httpx.Response(200, json={'data': [{'b64_json': encoded_png()}]})
        with patch.object(runtime, 'save_generated_images', side_effect=OSError('disk full')):
            await self.edit()
        self.assertEqual(self.errors()[0]['stage'], 'save')
        await self.edit()
        self.assertEqual(len(self.posts), 1)

    async def test_parallel_success_and_local_validation(self):
        await self.edit(index=0)
        self.assertEqual(self.errors()[0]['stage'], 'validate')
        self.reply = lambda req: httpx.Response(200, json={'data': [{'b64_json': encoded_png()}]})
        await asyncio.gather(self.edit('first'), self.edit('second'))
        self.assertEqual(len(self.rt.artifact_store.records), 2)
        self.assertFalse(self.pending.exists())
        self.assertEqual(len(self.posts), 2)
