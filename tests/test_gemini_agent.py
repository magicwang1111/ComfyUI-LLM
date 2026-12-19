import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from _loader import import_module

agent = import_module("gemini_agent")
media = import_module("gemini_media")
nodes = import_module("nodes")
llm = import_module("llm")
skills = import_module("skills_runtime")


def response(*parts, reason="STOP"):
    return {"candidates": [{"finishReason": reason, "content": {"role": "model", "parts": parts}}],
            "usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 20,
                              "candidatesTokenCount": 10, "thoughtsTokenCount": 5,
                              "toolUsePromptTokenCount": 4, "totalTokenCount": 119,
                              "promptTokensDetails": [{"modality": "VIDEO", "tokenCount": 80}]}}


class GeminiAgentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = nodes.LocalArtifactStore(self.root)
        self.requests = []
        self.answers = []
        self.runtime = agent.GeminiRuntime(
            registry=skills.SkillRegistry(), artifact_store=self.store, image_client=None,
            api_key="test-key", agent_model="gemini-4-argon", max_turns=100, thinking_level="high",
        )
        await self.runtime.client.aclose()
        self.runtime.client = httpx.AsyncClient(base_url="https://example.invalid", headers={"x-goog-api-key": "test-key"},
                                                transport=httpx.MockTransport(self.handle))
        self.addAsyncCleanup(self.runtime.close)
        self.decision = skills.RouteDecision("video-to-prompt", confidence=1)

    def handle(self, request):
        self.requests.append(json.loads(request.content))
        answer = self.answers.pop(0)
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def test_schema_and_limits(self):
        fields = nodes.Gemini4AgentNode.INPUT_TYPES()["required"]
        self.assertEqual(fields["agent_model"][1]["default"], "gemini-4-argon")
        self.assertEqual(len(fields["agent_model"][0]), 4)
        self.assertEqual(fields["thinking_level"][1]["default"], "high")
        self.assertFalse(fields["publish_to_oss"][1]["default"])
        self.assertEqual(fields["max_agent_turns"][1]["max"], self.runtime.max_turns)
        self.assertEqual(self.runtime.max_turns, 100)
        self.assertEqual(nodes.QwenAgentNode.INPUT_TYPES()["required"]["max_agent_turns"][1]["max"], 50)

    def test_path_and_group_isolation(self):
        allowed = self.root / 'out'
        allowed.mkdir()
        sample = allowed / 'item.mp4'
        sample.write_bytes(b'video')
        other = self.root / 'other.mp4'
        other.write_bytes(b'private')
        with patch.object(media, '_comfy_directory', return_value=allowed):
            labels = media.stage_gemini_media(self.store.inputs_dir, {}, {
                'original_mp4_10': sample, 'original_mp4_2': sample}, {})
            self.assertEqual(labels, ['original_mp4_2', 'original_mp4_10'])
            with self.assertRaises(ValueError):
                media.stage_gemini_media(self.store.inputs_dir, {}, {'original_mp4_1': other}, {})
        with self.assertRaises(ValueError):
            media.media_parts(self.store.inputs_dir, ['../other'])

    async def test_native_sdk_parallel_calls_and_signed_history(self):
        self.answers = [response(*[{'functionCall': {'name': 'list_input_files', 'id': k, 'args': {}},
                                   'thoughtSignature': 'signed-' + k} for k in ('a', 'b')]),
                        response({'text': 'private', 'thought': True}, {'text': 'done'})]
        self.assertEqual(await self.runtime.execute('复刻', self.decision, []), 'done')
        turns = self.requests[1]['contents']
        self.assertEqual(turns[1]['parts'][0]['thoughtSignature'], 'signed-a')
        self.assertEqual([p['functionResponse']['id'] for p in turns[2]['parts']], ['a', 'b'])
        self.assertNotIn('signed-a', str(self.runtime.events))
        self.assertEqual(self.requests[0]['generationConfig']['thinkingConfig']['thinkingLevel'], 'high')
        stats = self.runtime.usage_summary()
        self.assertEqual(stats['request_count'], 2)
        self.assertEqual(stats['modalities']['VIDEO'], 160)
        self.assertAlmostEqual(stats['estimated_cost_usd'], .00128)
        self.assertIn('0.001280', llm.format_cost_estimate(stats, agent=True))

    async def test_stream_without_done_and_mixed_labels(self):
        self.runtime.attachments = ['audio0','audio1']
        for label in self.runtime.attachments:
            (self.store.inputs_dir / (label+'.wav')).write_bytes(label.encode())
        self.runtime.image_labels = ['image2']
        path = self.root / 'image.png'
        Image.new('RGB', (8, 8)).save(path)
        decision = await self.runtime.route('比较音轨', 'auto', [path])
        self.answers = [httpx.Response(200, text='data: '+json.dumps(response({'text':'A'}, reason=None))+'\n\n'
                                       +'data: '+json.dumps(response({'text':'B'}))+'\n\n')]
        self.assertEqual(await self.runtime.execute('比较音轨', decision, [path]), 'AB')
        parts = self.requests[0]['contents'][0]['parts']
        self.assertEqual([p['text'] for p in parts if 'text' in p], ['image2 (tool index 1)','audio0','audio1','比较音轨'])
        self.assertEqual(self.runtime.usage_summary()['request_count'], 1)

    async def test_missing_channel_guides_user_without_changing_model(self):
        self.runtime.agent_model = "gemini-4-neon"
        error = {"code": "no_available_channel", "message": (
            "No available channel for model gemini-4-neon under group Direct (distributor) "
            "(request id: 20261219052812431910282A7ZI3b8t) test-key")}
        self.answers = [httpx.Response(503, json={"error": error})]
        with self.assertRaises(ValueError) as caught:
            await self.runtime.request("", [], 128, stream=True)
        message = str(caught.exception)
        for expected in ("gemini-4-neon 暂不可用", "暂无可用渠道", "agent_model", "gemini-4-argon",
                         "gemini-4-hydrogen", "HTTP 503", "no_available_channel", "20261219052812431910282A7ZI3b8t"):
            self.assertIn(expected, message)
        self.assertNotIn("test-key", message)
        self.assertNotIn("distributor", message)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.runtime.agent_model, "gemini-4-neon")
        with self.assertRaises(ValueError) as restored:
            nodes._workflow_result({"state": "recovery_required", "error": "ValueError: ValueError: " + message})
        self.assertEqual(str(restored.exception), message)

    async def test_unsupported_model_and_stream_error_keep_request_id(self):
        self.runtime.agent_model = "gemini-4-carbon"
        self.answers = [httpx.Response(404, headers={"x-request-id": "req-carbon"},
                                       json={"error": {"code": "model_not_found", "message": "test-key"}}),
                        httpx.Response(200, text='data: {"error":{"code":"no_available_channel","request_id":"sse-1234"}}\n\n')]
        for stream, reason, request_id in [(False, "不支持此模型", "req-carbon"), (True, "暂无可用渠道", "sse-1234")]:
            with self.assertRaises(ValueError) as caught:
                await self.runtime.request("", [], 128, stream=stream)
            self.assertIn(reason, str(caught.exception))
            self.assertIn(request_id, str(caught.exception))
            self.assertNotIn("test-key", str(caught.exception))
        self.assertEqual(len(self.requests), 2)

    async def test_ordinary_outage_and_quota_do_not_suggest_switching(self):
        self.answers = [httpx.Response(503, text="Gateway unavailable test-key"),
                        httpx.Response(429, json={"error": {"code": "quota_exceeded"}})]
        for reason in ("Gateway unavailable", "quota_exceeded"):
            with self.assertRaisesRegex(ValueError, reason) as caught:
                await self.runtime.request("", [], 128)
            self.assertNotIn("test-key", str(caught.exception))
            self.assertNotIn("改选", str(caught.exception))
        self.assertEqual(len(self.requests), 2)

    async def test_failures_not_replayed_or_delivered(self):
        self.answers = [httpx.Response(503, json={'error':{'message':'no available channel test-key'}}),
                        response({'text':'partial'}, reason='MAX_TOKENS')]
        with self.assertRaisesRegex(ValueError, 'HTTP 503') as caught:
            await self.runtime._inspect([{'text':'inspect'}])
        self.assertNotIn('test-key', str(caught.exception))
        with self.assertRaisesRegex(ValueError, 'MAX_TOKENS'):
            await self.runtime._inspect([{'text':'inspect'}])
        self.assertEqual(len(self.requests), 2)

    async def test_report_reuse_and_segment_retry(self):
        (self.store.inputs_dir/'audio0.wav').write_bytes(b'input')
        self.answers = [response({'text':'report'}),response({'text':'partial'}),
                        response({'text':'【第1段提示词】\n甲\n【第2段提示词】\n乙\n【剪辑说明】\n接'})]
        for _ in range(2):
            self.assertEqual(await self.runtime._report(['audio0'], 'focus'), 'report')
        result = await self.runtime.execute('【第1段提示词】\n【第2段提示词】\n【剪辑说明】', self.decision, [])
        self.assertIn('【第2段提示词】', result)
        self.assertEqual(len(self.requests), 3)
        self.assertNotIn('tools', self.requests[-1])
