"""Build the eight LiteGraph workflows. Adapted from the 20261201 drama workflow generator."""
import argparse
import json
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ROLES = ("男主穿搭", "女主穿搭", "男主面部", "男主身形", "女主面部", "女主身形")
IMAGES = [f"飞书20261215-1025{i}.png" for i in (18, 21, 23, 24, 26, 28)]
CLIP = "20261215-102442.mp4"
QWEN = "ComfyUI-LLM Qwen Agent"
HAPPY = "HappyWan Preview Reference To Video"
SEED = "ComfyUI-Seedance 2.5 Omni-to-Video"
BIND = ("图1男主穿搭，图2女主穿搭。图3男主面部，图4男主身形，图5女主面部，图6女主身形。"
        "人物图中的基础服装不作为造型。全程保留两张独立人脸及各自服装。"
        "音频1仅对应男主，音频2仅对应女主，只参考音色，不照读样音。"
        "两人自然中文对白，跨镜头与跨段音色一致。")
SPLIT = "ComfyUI-LLM Split Segments"
JOIN = "ComfyUI-LLM Timestamp Concat"


def port(name, kind="STRING", widget=False):
    item = {"name": name, "type": kind}
    if widget:
        item["widget"] = {"name": name}
    return item


def field(name):
    return port(name, widget=True)


class Graph:
    def __init__(self):
        self.nodes, self.links, self.groups = [], [], []

    def node(self, kind, title, xy, size, widgets=(), inputs=(), outputs=(), mode=0):
        n = dict(id=len(self.nodes)+1, type=kind, title=title, pos=list(xy), size=list(size),
                 flags={}, order=len(self.nodes), mode=mode, widgets_values=list(widgets),
                 inputs=[dict(i, link=None) for i in inputs], outputs=[dict(o, links=[]) for o in outputs],
                 properties={"Node name for S&R": kind})
        self.nodes.append(n)
        return n

    def link(self, src, dst, name, slot=0):
        idx = next(i for i, p in enumerate(dst["inputs"]) if p["name"] == name)
        inp, out = dst["inputs"][idx], src["outputs"][slot]
        assert inp["link"] is None and inp["type"] in (out["type"], "*")
        key = len(self.links) + 1
        out["links"].append(key)
        inp["link"] = key
        self.links.append([key, src["id"], slot, dst["id"], idx, out["type"]])

    def group(self, title, box, color):
        self.groups.append(dict(id=len(self.groups)+1, title=title, bounding=box, color=color, flags={}))

    def text(self, title, xy, size, value):
        return self.node("PrimitiveStringMultiline", title, xy, size, [value], outputs=[port("STRING")])

    def combine(self, title, xy, left, right, slot=0):
        n = self.node("StringConcatenate", title, xy, (355, 150), ["", "", "\n\n"],
                      [field("string_a"), field("string_b")], [port("STRING")])
        self.link(left, n, "string_a", slot)
        self.link(right, n, "string_b")
        return n

    def preview(self, title, xy, src, slot=0, height=390):
        n = self.node("PreviewAny", title, xy, (430, height), inputs=[port("source", "*")],
                      outputs=[port("STRING")])
        self.link(src, n, "source", slot)

    def data(self, name):
        return dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, "comfyui-llm/drama/"+name)), revision=0,
                    last_node_id=len(self.nodes), last_link_id=len(self.links), nodes=self.nodes,
                    links=self.links, groups=self.groups, config={}, version=0.4,
                    extra={"ds": {"scale": 0.42, "offset": [95, 155]}})


def assets(g, images, voices):
    group = g.node("ComfyUI-Seedance Create Asset Group", "共享资产组 · ailookora",
                   (1440, 1910), (405, 255),
                   ["virtual_person_group", "AIGC virtual person references", "ailookora", "AIGC"],
                   outputs=[port(k) for k in ("group_id", "project_name", "group_type", "name")])
    refs = []
    for i, source in enumerate(images + voices):
        kind = "Image" if i < 6 else "Audio"
        label = f"图{i+1} · {ROLES[i]}" if i < 6 else ("音频1 · 男主" if i == 6 else "音频2 · 女主")
        n = g.node("ComfyUI-Seedance Upload Asset", f"资产 {i+1:02}  ·  {label}",
                   (1950 + (i%4)*455, 1830 + (i//4)*395), (420, 305),
                   ["group-", kind, "", "ailookora", "virtual_person_group", True],
                   [port("image", "IMAGE"), port("video", "VIDEO"), port("audio", "AUDIO"),
                    field("group_id"), field("project_name"), field("name")],
                   [port(k) for k in ("asset_uri", "group_id", "asset_id", "asset_type", "status", "asset_url")])
        g.link(source, n, kind.lower())
        g.link(group, n, "group_id")
        g.link(group, n, "project_name", 1)
        g.link(group, n, "name", 3)
        refs.append(n)
    g.group("05   Seedance  ·  六图两音注册后供各段共用", [1400, 1750, 2390, 850], "#775c8c")
    return refs


def build(remix, seed, count, date="20261215"):
    g = Graph()
    seconds = 30 if seed else 45
    total = seconds * count
    engine = "Seedance2.5" if seed else "HappyWan"
    entry = "一键拍同款" if remix else "一句话成片"
    name = f"{date}_{entry}_Qwen_{engine}_{total}s"
    images = []
    for i, (label, filename) in enumerate(zip(ROLES, IMAGES)):
        images.append(g.node("LoadImage", f"图{i+1}  ·  {label}", ((i%2)*320, (i//2)*420),
                             (285, 350), [filename, "image"], outputs=[port("IMAGE", "IMAGE"), port("MASK", "MASK")]))
    g.group("01   造型与人物  ·  按编号替换", [-25, -75, 660, 1315], "#32687d")
    voices = []
    for i, label in enumerate(["男主", "女主"]):
        file = ("原主播.mp3", "小韩.m4a")[i]
        audio = g.node("LoadAudio", f"音频{i+1}  ·  {label}干声", (i*320, 1380), (285, 200),
                       [file, None, ""], outputs=[port("AUDIO", "AUDIO")])
        trim = g.node("TrimAudioDuration", f"{label}  ·  前 10 秒音色参考", (i*320, 1650),
                      (285, 125), [0.0, 10.0], [port("audio", "AUDIO")], [port("AUDIO", "AUDIO")])
        g.link(audio, trim, "audio")
        voices.append(trim)
    g.group("02   角色声音  ·  每段共用同一人声", [-25, 1300, 660, 535], "#8b6342")
    story = ("按短剧复刻 Skill 逐镜还原本次参考片。仅按素材说明替换人物、穿搭和音色，按目标时长调整节奏。保留原剧情、事件顺序、可核实的原对白、声音表演、运镜与特效，不擅自改编或补写。"
             if remix else "两人赴约时都以为对方穿错了场合，最后才发现约的是同一个地方。用反转自然展示两套穿搭。")
    idea = g.text("拍同款要求" if remix else "一句话创意", (710, 0), (440, 170), story)
    binding_text = BIND.replace("两人自然中文对白", "保留原片对白语言和语气") if remix else BIND
    info = g.text("素材说明  ·  改图时同步修改", (710, 245), (440, 215), binding_text)
    request = g.combine("组合需求与素材说明", (710, 535), idea, info)
    rule = f"只输出文字，写可直接交给{engine}的{total}秒竖屏9:16双人短剧提示词。"
    if remix:
        rule += "按原片证据保留画内声音与关键音效，排除背景配乐。无法核实的内容不得编造。"
    else:
        rule += "按镜头安排动作与逐字对白，卖点须有画面依据。全程无字幕、无水印、无背景音乐、无环境音和音效，仅保留人物对白。"
    if count == 2:
        reference = "timeline-and-segmentation" if remix else "independent-segments"
        rule += (f"\n依照 references/{reference}.md 写两个各{seconds}秒、独立从0到{seconds}秒计时的连续片段。"
                 "各段重述人物、衣着、道具和空间状态，前段台词说完，后段接续动作。严格按以下三个独占一行的标记依次输出，不加其他标题。"
                 "\n【第1段提示词】\n第一段完整内容\n【第2段提示词】\n第二段完整内容\n【剪辑说明】\n末镜与首镜的衔接。")
    else:
        rule += f"时间轴从0至{seconds}秒，只输出一段完整提示词。"
    rules = g.text(f"交付规则  ·  {count} × {seconds} 秒", (710, 765), (440, 280), rule)
    task = g.combine("提交给千问", (710, 1125), request, rules)
    skill = "短剧复刻（视频转提示词）" if remix else "短剧原创剧本"
    g.group(f"03   {entry}  ·  {total} 秒", [685, -75, 500, 1405], "#42765d")
    agent = g.node(QWEN, f"Qwen4 Max  ·  {skill}", (1260, 0), (535, 685),
                   ["", "qwen4-max", skill, "gpt-image-2", "medium", "ComfyUI-LLM-Agent", 20, False, 0, ""],
                   [port(f"reference_images.image{i}", "IMAGE") for i in range(7)] +
                   [port("images", "IMAGE"), port("mask", "MASK"), port("video", "VIDEO"),
                    port("original_mp4"), port("audio", "AUDIO"), field("prompt")],
                   [port("images", "IMAGE"), port("text"), dict(port("video", "VIDEO"), shape=6)])
    g.link(task, agent, "prompt")
    for i, im in enumerate(images):
        g.link(im, agent, f"reference_images.image{i}")
    if remix:
        clip = g.node("LoadVideo", "参考片  ·  仅供 Omni 解读", (1260, 770), (400, 720), [CLIP, "image"],
                      outputs=[port("VIDEO", "VIDEO")])
        g.link(clip, agent, "video")
    g.group("04   千问策划  ·  本地 Skill", [1230, -75, 600, 1620 if remix else 815], "#345d88")
    g.preview("千问完整输出", (1980, 0), agent, 1, 470)
    supplemental = g.text("成片补充需求  ·  各段共用", (2480, 0), (420, 220),
                          "保持原片表演、镜头风格及声画同步，替换后人物和服装跨镜一致。" if remix else
                          "自然写实，人物说话口型与台词同步。保持两人造型稳定，避免遮挡服装关键细节。")
    binding = g.combine("角色与补充约束", (2480, 305), info, supplemental)
    if count == 2:
        split = g.node(SPLIT, "拆出两段和剪辑说明", (1980, 555), (415, 125),
                       inputs=[port("text")], outputs=[port(k) for k in ("segment_1", "segment_2", "edit_note")])
        g.link(agent, split, "text", 1)
        g.preview("衔接检查  ·  不传给生成模型", (2480, 550), split, 2, 220)
    g.group("提示词  ·  脚本与补充要求", [1945, -75, 1000, 910], "#42765d")
    refs = assets(g, images, voices) if seed else []
    downloads = []
    for i in range(count):
        y = i*855
        label = f"第{i+1}段  ·  {seconds} 秒" if count == 2 else f"{seconds} 秒成片"
        script = g.combine("加入补充需求  ·  "+label, (3370, y), split if count == 2 else agent,
                           binding, i if count == 2 else 1)
        g.preview("最终提示词  ·  "+label, (3370, y+235), script, height=485)
        sockets = [field("prompt")]
        for kind, length in (("image", 0 if seed else 6), ("video", 0), ("audio", 0 if seed else 2)):
            sockets.extend(port(f"{kind}_{j:02}", kind.upper()) for j in range(1, length+2))
        if seed:
            sockets.extend(port(f"asset_{j:02}") for j in range(1, 10))
            values = ["doubao-seedance-2-5-260628", "reference", "", "720p", str(seconds), "9:16", "开启", False, "mp4", False]
            outputs = ["url", "video_id", "file_path"]
        else:
            values = ["", "reference", "720P", "9:16", seconds, True, False, "happywan"]
            outputs = ["video_url", "task_id", "last_frame_url"]
        render = g.node(SEED if seed else HAPPY, f"{engine}  ·  {label}", (3880, y), (455, 730),
                        values, sockets, [port(k) for k in outputs])
        g.link(script, render, "prompt")
        sources_by_kind = {"asset": refs} if seed else {"image": images, "audio": voices}
        for kind, sources in sources_by_kind.items():
            for j, src in enumerate(sources, 1):
                g.link(src, render, f"{kind}_{j:02}")
        preview = g.node(("ComfyUI-Seedance" if seed else "Wan 3.0 API")+" Preview Video",
                         "下载并预览  ·  "+label, (4410, y), (420, 730),
                         inputs=[port("video_url")], outputs=[port("file_path")])
        g.link(render, preview, "video_url")
        downloads.append(preview)
        g.group(engine+"  ·  "+label, [3335, y-75, 1535, 835], "#71527f")
    if count == 2:
        join = g.node(JOIN, f"自动拼接  ·  {total} 秒", (4970, 250), (480, 815),
                      [], [port("video_1"), port("video_2")],
                      [port("video", "VIDEO"), port("file_path")])
        for i, source in enumerate(downloads, 1):
            g.link(source, join, f"video_{i}")
    return name, g.data(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--date", choices=("20261215", "20261222"), default="20261215")
    parser.add_argument("--check", action="store_true", help="Compare with generated graphs without writing")
    args = parser.parse_args()
    args.out = args.out or ROOT.with_name(f"drama_{args.date}")
    if not args.check:
        args.out.mkdir(exist_ok=True, parents=True)
    for remix in (False, True):
        for seed in (False, True):
            for count in (1, 2):
                name, graph = build(remix, seed, count, args.date)
                path = args.out / (name+".json")
                text = json.dumps(graph, ensure_ascii=False, indent=2)+"\n"
                if args.check:
                    if path.read_text(encoding="utf8") != text:
                        raise SystemExit(f"Outdated workflow: {path}")
                else:
                    path.write_text(text, encoding="utf8", newline="\n")
                print(name, len(graph["nodes"]), len(graph["links"]))


if __name__ == "__main__":
    main()
