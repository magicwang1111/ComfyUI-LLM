import tempfile
import unittest
from pathlib import Path

import av
import numpy as np

from _loader import import_module

media = import_module("qwen_media")


class MediaTests(unittest.TestCase):
    def test_video_cut_uses_frame_timestamps(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "sample.mp4"
            with av.open(str(path), "w") as output:
                stream = output.add_stream("mpeg4", rate=4)
                stream.width, stream.height = 64, 48
                for i in range(16):
                    pixels = np.zeros((48, 64, 3), dtype=np.uint8)
                    pixels[:, :, 0 if i < 8 else 2] = 255
                    frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
                    for packet in stream.encode(frame):
                        output.mux(packet)
                for packet in stream.encode():
                    output.mux(packet)
            evidence = media.video_evidence(path)
            self.assertIn("2.000s", evidence)
            self.assertIn("4.00 秒", evidence)
            self.assertIn("音轨：无", evidence)

    def test_conflicting_video_inputs(self):
        with self.assertRaisesRegex(ValueError, "either"):
            media.stage_media(None, object(), "another.mp4", None, 0)
