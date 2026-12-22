import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

from _loader import import_module

nodes = import_module("nodes")
skill_prompt = import_module("skill_prompt_nodes")
skills_runtime = import_module("skills_runtime")


def write_clip(path, width=360, height=640, fps=25, seconds=2, audio=True):
    with av.open(str(path), "w") as container:
        video = container.add_stream("libx264", rate=fps)
        video.width, video.height, video.pix_fmt = width, height, "yuv420p"
        sound = container.add_stream("aac", rate=44100) if audio else None
        for index in range(fps * seconds):
            frame = av.VideoFrame.from_ndarray(np.full((height, width, 3), index % 255, np.uint8), format="rgb24")
            container.mux(video.encode(frame))
        container.mux(video.encode())
        if sound:
            samples = 1024
            for index in range(44100 * seconds // samples):
                frame = av.AudioFrame.from_ndarray(np.zeros((1, samples), np.float32), format="fltp", layout="mono")
                frame.sample_rate, frame.pts, frame.time_base = 44100, index * samples, Fraction(1, 44100)
                container.mux(sound.encode(frame))
            container.mux(sound.encode())


class FileVideo:
    def __init__(self, source):
        self.source = source

    def save_to(self, path, format, codec):
        Path(path).write_bytes(Path(self.source).read_bytes())


class SkillPromptTests(unittest.TestCase):
    def test_drama_skills_are_registered_with_labels(self):
        registry = skills_runtime.SkillRegistry()
        self.assertEqual(registry.errors, [])
        for name in ("fashion-drama-video-prompts", "video-to-prompt"):
            self.assertIn(name, registry.names())
            self.assertIn(name, nodes.SKILL_LABELS)

    def test_drama_skills_deliver_text_without_image_artifacts(self):
        agent_runtime = import_module("agent_runtime")
        registry = skills_runtime.SkillRegistry()
        self.assertEqual(agent_runtime.TEXT_DELIVERY_SKILLS, {"fashion-drama-video-prompts", "video-to-prompt"})
        self.assertTrue(agent_runtime.TEXT_DELIVERY_SKILLS <= set(registry.names()))

    def test_skill_prompt_includes_skill_and_markdown_references(self):
        text, = nodes.SkillPromptNode().load("video-to-prompt", True)
        self.assertTrue(text.startswith("---\nname: video-to-prompt"))
        self.assertIn("<!-- 参考文件：references/model-and-delivery.md -->", text)
        self.assertIn("<!-- 参考文件：references/evidence-and-transcription.md -->", text)
        bare, = nodes.SkillPromptNode().load("video-to-prompt", False)
        self.assertNotIn("参考文件：", bare)

    def test_skill_prompt_defaults_to_video_to_prompt(self):
        spec = nodes.SkillPromptNode.INPUT_TYPES()["required"]["skill"]
        self.assertEqual(spec[1]["default"], "video-to-prompt")

    def test_video_info_measures_clip(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mp4"
            write_clip(source)
            text, = nodes.VideoInfoNode().probe(FileVideo(source))
        self.assertIn("分辨率 360×640（竖屏 9:16）", text)
        self.assertIn("帧率 25.00 fps", text)
        self.assertIn("音轨：有", text)
        self.assertRegex(text, r"时长 2\.\d\d 秒")

    def test_video_info_reports_missing_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "clip.mp4"
            write_clip(source, width=640, height=360, audio=False)
            text, = nodes.VideoInfoNode().probe(FileVideo(source))
        self.assertIn("横屏 16:9", text)
        self.assertIn("音轨：无", text)


if __name__ == "__main__":
    unittest.main()
