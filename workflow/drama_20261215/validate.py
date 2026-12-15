"""Validate UI graphs against the installed ComfyUI backend without submitting tasks."""
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

from generate import ROOT, QWEN, HAPPY, SEED, SPLIT, JOIN

COMFY = ROOT.parents[3]
sys.path.insert(0, str(COMFY))
from comfy.cli_args import args
args.cpu = True
import folder_paths
if len(sys.argv) == 2:
    folder_paths.set_input_directory(str(Path(sys.argv.pop()).resolve()))
import execution
import nodes
from comfy_extras import nodes_audio, nodes_preview_any, nodes_primitive, nodes_string, nodes_video

REG = nodes.NODE_CLASS_MAPPINGS
REG.update(nodes_preview_any.NODE_CLASS_MAPPINGS)
for cls in (nodes_audio.LoadAudio, nodes_audio.TrimAudioDuration, nodes_video.LoadVideo, nodes_primitive.StringMultiline, nodes_string.StringConcatenate):
    REG[cls.define_schema().node_id] = cls
for i, folder in enumerate(("ComfyUI-LLM", "ComfyUI-Wan3.0-API", "ComfyUI-Seedance")):
    spec = importlib.util.spec_from_file_location(f"drama_plugin_{i}", COMFY / "custom_nodes" / folder / "__init__.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    REG.update(mod.NODE_CLASS_MAPPINGS)


def validate_graph(data):
    by_id = {node["id"]: node for node in data["nodes"]}
    links = {edge[0]: edge for edge in data["links"]}
    assert len(links) == len(data["links"]) and len(by_id) == len(data["nodes"])
    for key, src, slot, dst, target, kind in links.values():
        out, inp = by_id[src]["outputs"][slot], by_id[dst]["inputs"][target]
        assert key in out["links"] and inp["link"] == key
        assert kind == out["type"] and inp["type"] in ("*", kind)
    prompt = {}
    for n in by_id.values():
        kind = n["type"]
        cls = REG[kind]
        assert n["mode"] == 0
        schema = cls.INPUT_TYPES()
        required, optional = schema["required"], schema.get("optional", {})
        fields = [k for k, info in (*required.items(), *optional.items())
                  if (isinstance(info[0], list) or info[0] in ("INT", "STRING", "FLOAT", "BOOLEAN", "COMBO"))
                  and not (len(info) > 1 and info[1].get("forceInput"))]
        values = n["widgets_values"]
        if kind not in ("LoadAudio", "LoadVideo", "LoadImage"):
            assert len(fields) == len(values), (kind, fields, values)
        inputs = dict(zip(fields, values))
        for item in n["inputs"]:
            if item["link"] is None:
                continue
            _, src, slot, _, _, _ = links[item["link"]]
            if by_id[src]["mode"] != 2:
                name = item["name"]
                assert name in required or name in optional or name.startswith("reference_images."), (kind, name)
                inputs[name] = [str(src), slot]
        prompt[str(n["id"])] = {"class_type": kind, "inputs": inputs}
    return prompt


async def main():
    files = sorted(ROOT.glob("20261215_*.json"))
    assert len(files) == 8
    for path in files:
        data = json.loads(path.read_text(encoding="utf8"))
        prompt = validate_graph(data)
        def matching(key):
            return [n["inputs"] for n in prompt.values() if n["class_type"] == key]
        agent, = matching(QWEN)
        assert agent["agent_model"] == "qwen4-max"
        assert ("video" in agent) == ("一键拍同款" in path.name)
        assert len([k for k in agent if k.startswith("reference_images.")]) == 6
        assert len(matching("TrimAudioDuration")) == len(matching("LoadAudio")) == 2
        assert all((t["start_index"], t["duration"]) == (0, 10) for t in matching("TrimAudioDuration"))
        assert all(set(join) == {"video_1", "video_2"} for join in matching(JOIN))
        engines = matching(SEED) or matching(HAPPY)
        assert len(engines) == 1 + len(matching(SPLIT)) == 1 + len(matching(JOIN))
        assert sum(int(n["duration"]) for n in engines) == int(path.stem.split("_")[-1][:-1])
        for entry in engines:
            assert not any(k.startswith("video_") for k in entry)
            if matching(SEED):
                group, = matching("ComfyUI-Seedance Create Asset Group")
                assert (group["project_name"], group["group_type"], group["name"]) == (
                    "ailookora", "AIGC", "virtual_person_group")
                assert not any(k.startswith(("image_", "audio_")) for k in entry)
                assert len(matching("ComfyUI-Seedance Upload Asset")) == 8
                for idx in range(1, 9):
                    ref = entry[f"asset_{idx:02}"]
                    assert ref == engines[0][f"asset_{idx:02}"] and ref[1] == 0
                    upload = prompt[ref[0]]["inputs"]
                    assert upload["asset_type"] == ("Image" if idx <= 6 else "Audio")
                    assert upload["wait_for_active"] is True
                    for key, slot in (("group_id", 0), ("project_name", 1), ("name", 3)):
                        assert upload[key][1] == slot and prompt[upload[key][0]]["inputs"] == group
                    if idx <= 6:
                        assert upload["image"] == agent[f"reference_images.image{idx-1}"]
                    else:
                        trim = prompt[upload["audio"][0]]["inputs"]
                        source = prompt[trim["audio"][0]]["inputs"]
                        assert source["audio"] == ("原主播.mp3" if idx == 7 else "小韩.m4a")
            else:
                assert len([k for k in entry if k.startswith("audio_")]) == 2
                assert len([k for k in entry if k.startswith("image_")]) == 6
        ok, error, outputs, errors = await execution.validate_prompt(data["id"], prompt, None)
        assert ok and not errors, (path.name, error, str(errors)[:800])
        print(path.name, len(outputs), "validated outputs")


if __name__ == "__main__":
    asyncio.run(main())
