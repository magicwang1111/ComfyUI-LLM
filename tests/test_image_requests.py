import asyncio
import base64
import io
import json
import os
import unittest
from unittest.mock import patch

import httpx
import numpy as np
from PIL import Image

from _loader import import_module
from test_bailian import STREAM, FakeVideo, make_client

llm = import_module("llm")
bailian = import_module("bailian")


class ImageRequestTests(unittest.TestCase):
    def setUp(self):
        self.options = {}
        config = patch.object(llm, "load_config", return_value={"image_compression": self.options})
        config.start()
        self.addCleanup(config.stop)
        self.image = np.zeros((1, 160, 800, 3), dtype=np.float32)

    def test_single_image_providers_match_actual_jpeg_bytes(self):
        self.options.update(max_long_edge=400, jpeg_quality=72)
        for provider, model in [("gpt", "gpt-5.5"), ("gpt", "gpt-5.4-pro"),
                                ("claude", "claude-sonnet-5"), ("qwen", "qwen3.7-max")]:
            with self.subTest(model=model):
                args = provider, model, "medium", "system", "描述商品"
                path, payload = llm.build_request(*args, self.image)
                if provider == "claude":
                    source = payload["messages"][0]["content"][0]["source"]
                    self.assertEqual(source["media_type"], "image/jpeg")
                    data = source["data"]
                else:
                    if path == "/v1/responses":
                        url = payload["input"][0]["content"][1]["image_url"]
                    else:
                        url = payload["messages"][-1]["content"][1]["image_url"]["url"]
                    prefix, data = url.split(",")
                    self.assertEqual(prefix, "data:image/jpeg;base64")
                with Image.open(io.BytesIO(base64.b64decode(data))) as image:
                    self.assertEqual((image.format, image.size), ("JPEG", (400, 80)))
                with self.assertRaisesRegex(ValueError, "Exactly one"):
                    llm.build_request(*args, self.image.repeat(2, axis=0))

    def test_bailian_preserves_video_then_jpeg_batch(self):
        seen = []

        def handler(request):
            seen.append(json.loads(request.content))
            return httpx.Response(200, content=STREAM)

        with patch.object(bailian, "create_bailian_client", return_value=make_client(handler)):
            asyncio.run(bailian.generate_bailian(
                "qwen3.8-omni-flash", "low", "", "描述", self.image.repeat(2, axis=0), FakeVideo(),
            ))
        parts = seen[0]["messages"][0]["content"]
        self.assertEqual([p["type"] for p in parts], ["video_url", "image_url", "image_url", "text"])
        for part in parts[1:3]:
            self.assertTrue(part["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/"))

    def test_provider_override_preserves_png_and_keeps_guard_enabled(self):
        self.options.update(providers={"claude": {"enabled": False}})
        args = "claude", "claude-sonnet-5", "low", "", "描述", self.image
        _, payload = llm.build_request(*args)
        source = payload["messages"][0]["content"][0]["source"]
        with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as image:
            self.assertEqual((image.format, image.size), ("PNG", (800, 160)))
        self.options["providers"]["claude"]["max_request_mb"] = 0.0001
        with self.assertRaisesRegex(ValueError, "请求未发送"):
            llm.build_request(*args)
        llm.build_request("gpt", "gpt-5.5", "low", "", "describe", self.image)
        with patch.dict(os.environ, COMFYUI_LLM_CLAUDE_MAX_BODY_BYTES="50000"):
            llm.build_request(*args)

    def test_invalid_options_fail_before_encoding(self):
        for options in ({"max_request_mb": 0}, {"jpeg_quality": 101}, {"enabled": "false"},
                        {"min_long_edge": 2000}, {"providers": []}):
            with self.subTest(options=options), patch.dict(self.options, options):
                with self.assertRaisesRegex(ValueError, "image_compression"):
                    llm.build_request("gpt", "gpt-5.5", "low", "", "describe", self.image)

    def test_text_requests_blocked_before_transport(self):
        self.options.update(max_request_mb=0.001)

        def unexpected(request):
            self.fail("oversize request reached transport")

        async def run():
            client = llm.VapeurLLMClient("test", transport=httpx.MockTransport(unexpected))
            direct = make_client(unexpected)
            try:
                payload = {"messages": [{"role": "user", "content": "商品" * 200}]}
                for provider in ("gpt", "claude", "gemini", "deepseek", "qwen"):
                    with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, "请求未发送"):
                        await client.generate(provider, "/test", payload)
                with self.assertRaisesRegex(ValueError, "请求未发送"):
                    await direct.chat(payload)
            finally:
                await client.close()
                await direct.close()

        asyncio.run(run())
