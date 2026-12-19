"""Stage indexed Comfy inputs locally. Jobs carry labels only, never base64."""
import base64
import re
import shutil
import wave
from pathlib import Path

from .artifact_store import _comfy_directory
from .llm import MAX_INLINE_VIDEO_BYTES
from .qwen_media import video_evidence


_LABEL = re.compile(r"(video|original_mp4_|audio)([0-9]{1,2})")


def _file(directory, label):
    if not _LABEL.fullmatch(label):
        raise ValueError("Invalid Gemini media label.")
    mime, ext = ("audio/wav", ".wav") if label.startswith("audio") else ("video/mp4", ".mp4")
    path = (directory / (label + ext)).resolve()
    if path.parent != directory.resolve():
        raise ValueError("Invalid Gemini media path.")
    return path, mime


def _check_size(size):
    if not 0 < size <= MAX_INLINE_VIDEO_BYTES:
        raise ValueError("Gemini 内联音视频合计须在 64 MiB 以内，请裁剪或压缩素材。")


def stage_gemini_media(directory, videos, original_mp4s, audios):
    labels = []
    size = 0
    for prefix, group in (("video", videos), ("original_mp4_", original_mp4s), ("audio", audios)):
        if not group:
            continue
        if any(not _LABEL.fullmatch(k) or not k.startswith(prefix) for k in group):
            raise ValueError(f"Invalid {prefix} input.")
        for label in sorted(group, key=lambda k: int(k[len(prefix):])):
            item = group[label]
            path, _ = _file(directory, label)
            if prefix == "video":
                item.save_to(str(path), format="mp4", codec="h264")
            elif prefix == "original_mp4_":
                source = Path(item).resolve()
                if (source.suffix.lower() != ".mp4" or not source.is_file()
                        or not source.is_relative_to(_comfy_directory("output"))):
                    raise ValueError(f"{label} 必须是 ComfyUI output 下的 MP4 文件。")
                _check_size(size + source.stat().st_size)
                shutil.copyfile(source, path)
            else:
                samples = item["waveform"]
                if samples.ndim != 3 or samples.shape[0] != 1 or samples.shape[1] not in (1, 2):
                    raise ValueError(f"{label} 需要一条单声道或双声道音频。")
                _check_size(samples.numel() * 2)
                pcm = samples[0].detach().float().cpu().numpy().T
                with wave.open(str(path), "wb") as out:
                    out.setparams((pcm.shape[1], 2, int(item["sample_rate"]), 0, "NONE", ""))
                    out.writeframes((pcm.clip(-1, 1) * 32767).astype("<i2").tobytes())
            length = path.stat().st_size
            _check_size(length)
            size += length
            _check_size(size)
            labels.append(label)
    return labels


def media_parts(directory, labels):
    parts = []
    total = 0
    for label in labels:
        path, mime = _file(directory, label)
        size = path.stat().st_size
        _check_size(size)
        total += size
        _check_size(total)
        description = label
        if mime == "video/mp4":
            description += " · " + video_evidence(path)
        parts.extend([{"text": description}, {"inlineData": {
            "mimeType": mime, "data": base64.b64encode(path.read_bytes()).decode("ascii"),
        }}])
    return parts
