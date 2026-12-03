import asyncio
import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

from _loader import import_module
from test_nodes import FakeClient

nodes = import_module("nodes")
llm = import_module("llm")


class FakeVideo:
    def save_to(self, path, format, codec):
        assert format == "mp4"
        assert codec == "h264"
        Path(path).write_bytes(b"video-with-audio")


class VideoTests(unittest.TestCase):
    def test_original_mp4_preserves_bytes_and_checks_output_directory(self):
        client = FakeClient()
        with tempfile.TemporaryDirectory() as directory, patch.object(nodes, "_comfy_directory", return_value=Path(directory).resolve()), patch.object(nodes, "create_runtime_client", return_value=client):
            source = Path(directory) / "wan.mp4"
            source.write_bytes(bytes(range(256)))
            node = nodes.GeminiLLMNode()
            asyncio.run(node.generate(model="gemini-3.5-flash", user_prompt="describe", original_mp4=str(source)))
            data = client.calls[0][2]["contents"][0]["parts"][-1]["inlineData"]["data"]
            self.assertEqual(base64.b64decode(data), source.read_bytes())
            with self.assertRaises(ValueError):
                asyncio.run(node.generate(model="gemini-3.5-flash", user_prompt="describe", original_mp4=str(source.parent.parent / "outside.mp4")))

    def test_only_gemini_exposes_video(self):
        self.assertEqual(nodes.GeminiLLMNode.INPUT_TYPES()["optional"]["video"], ("VIDEO",))
        self.assertNotIn("video", nodes.GPTLLMNode.INPUT_TYPES()["optional"])
        self.assertNotIn("video", nodes.QwenLLMNode.INPUT_TYPES()["optional"])
        self.assertNotIn("video_frames", nodes.QwenLLMNode.INPUT_TYPES()["optional"])

    def test_qwen_does_not_sample_video(self):
        client = FakeClient()
        with patch.object(llm, "sample_qwen_video", side_effect=AssertionError("Video sampling disabled")) as sample:
            with patch.object(nodes, "create_runtime_client", return_value=client):
                text, _ = asyncio.run(nodes.QwenLLMNode().generate(
                    model="qwen3.8-max", user_prompt="describe",
                ))
            sample.assert_not_called()
        self.assertEqual(text, "final")

    def test_video_and_product_reach_gemini_and_return_text(self):
        client = FakeClient()
        with patch.object(nodes, "create_runtime_client", return_value=client):
            text, raw = asyncio.run(nodes.GeminiLLMNode().generate(
                model="gemini-3.5-flash", user_prompt="产品：纯棉T恤，写30秒口播",
                video=FakeVideo(),
            ))
        provider, path, payload = client.calls[0]
        self.assertEqual(provider, "gemini")
        parts = payload["contents"][0]["parts"]
        self.assertIn("纯棉T恤", parts[0]["text"])
        self.assertEqual(parts[-1]["inlineData"]["mimeType"], "video/mp4")
        self.assertEqual(base64.b64decode(parts[-1]["inlineData"]["data"]), b"video-with-audio")
        self.assertIn("产品资料", payload["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(text, "final")
        self.assertTrue(client.closed)

    def test_gemini_sends_each_image_in_batch_in_order(self):
        images = np.eye(3, dtype=np.float32)[:, None, None, :]
        for video in (None, FakeVideo()):
            with self.subTest(video=video is not None):
                client = FakeClient()
                with patch.object(nodes, "create_runtime_client", return_value=client):
                    text, _ = asyncio.run(nodes.GeminiLLMNode().generate(
                        model="gemini-3.5-flash", user_prompt="describe",
                        image=images, video=video,
                    ))
                parts = client.calls[0][2]["contents"][0]["parts"]
                self.assertEqual(parts[0], {"text": "describe"})
                expected = ["image/png"] * 3 + (["video/mp4"] if video else [])
                self.assertEqual([part["inlineData"]["mimeType"] for part in parts[1:]], expected)
                for part, color in zip(parts[1:4], images[:, 0, 0, :]):
                    raw = base64.b64decode(part["inlineData"]["data"])
                    with Image.open(io.BytesIO(raw)) as image:
                        self.assertEqual(image.getpixel((0, 0)), tuple((color * 255).astype(int)))
                self.assertEqual(text, "final")

    def test_custom_system_prompt_is_preserved(self):
        client = FakeClient()
        with patch.object(nodes, "create_runtime_client", return_value=client):
            asyncio.run(nodes.GeminiLLMNode().generate(
                model="gemini-3.5-flash", system_prompt="只转写原口播",
                user_prompt="转写", video=FakeVideo(),
            ))
        self.assertEqual(client.calls[0][2]["systemInstruction"]["parts"][0]["text"], "只转写原口播")

    def test_oversize_video_fails_before_api_request(self):
        with patch.object(llm, "MAX_INLINE_VIDEO_BYTES", 3):
            with self.assertRaisesRegex(ValueError, "too large"):
                llm.encode_video(FakeVideo())

    def test_empty_video_fails(self):
        class EmptyVideo:
            def save_to(self, path, format, codec):
                Path(path).write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "empty"):
            llm.encode_video(EmptyVideo())
