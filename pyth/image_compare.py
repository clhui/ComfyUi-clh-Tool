#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图像 / 音频 / 视频的一致性比较节点，返回 True / False，以及不一致时指定的输出。"""

import math
import os
import shutil
from fractions import Fraction

import folder_paths
import numpy as np
import torch
from PIL import Image, ImageDraw, ImageFont, ImageOps

from comfy_api.latest import InputImpl, Types
from comfy_extras.nodes_audio import load as load_audio_file

PACK_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT_PATH = os.path.join(PACK_DIR, "font", "simhei.ttf")
PLACEHOLDER_DIR = os.path.join(PACK_DIR, "placeholder")

TOLERANCE_INPUT = ("FLOAT", {
    "default": 0.0,
    "min": 0.0,
    "max": 1.0,
    "step": 0.001,
    "tooltip": "允许的最大像素差（0~1）。0 表示尺寸和每个像素都必须完全一致；1/255 约等于 0.0039，"
               "放到 0.004 左右可以放过 JPEG 重编码那种细微差异"
})


def _install_placeholders():
    """把节点自带的占位素材装进 input 目录，包拷到别的 ComfyUI 也能直接选到。"""
    input_dir = folder_paths.get_input_directory()
    for name in os.listdir(PLACEHOLDER_DIR):
        target = os.path.join(input_dir, name)
        if not os.path.exists(target):
            shutil.copyfile(os.path.join(PLACEHOLDER_DIR, name), target)


try:
    _install_placeholders()
except OSError:
    # input 目录只读或没权限时装不进去，不该连累整个包加载
    pass


def _fit(draw, text, size, limit):
    """按文本实际宽度缩字号，避免长标题被画布裁掉。"""
    font = ImageFont.truetype(FONT_PATH, size)
    while size > 10 and draw.textlength(text, font=font) > limit:
        size -= 2
        font = ImageFont.truetype(FONT_PATH, size)
    return font


def _placeholder(image, title, hint):
    """按参考图尺寸生成一张写着说明文字的占位图。"""
    width, height = image.shape[2], image.shape[1]
    canvas = Image.new("RGB", (width, height), (22, 22, 26))
    draw = ImageDraw.Draw(canvas)
    limit = width * 0.86
    font = _fit(draw, title, max(14, min(width, height) // 10), limit)
    if draw.textlength(title, font=font) > limit:
        # 缩到最小字号也放不下，说明画布太小，退化成中间的绿色色块
        pad = max(1, min(width, height) // 4)
        draw.rectangle((pad, pad, width - pad - 1, height - pad - 1), fill=(47, 158, 68))
    else:
        small = _fit(draw, hint, max(12, font.size // 3), limit)
        draw.text((width // 2, height // 2 - font.size // 2), title, font=font, fill=(47, 158, 68), anchor="mm")
        draw.text((width // 2, height // 2 + font.size), hint, font=small, fill=(150, 150, 158), anchor="mm")
    array = np.asarray(canvas, dtype=np.float32) / 255.0
    return torch.from_numpy(array).unsqueeze(0).to(image.device)


def _placeholder_audio(sample_rate):
    """0.3 秒的提示音，标记「本次没有新音频」。"""
    length = max(1, int(sample_rate * 0.3))
    tone = torch.sin(2 * math.pi * 660 * torch.linspace(0, 0.3, length)) * 0.25
    fade = max(1, length // 10)
    ramp = torch.linspace(0, 1, fade)
    tone[:fade] *= ramp
    tone[-fade:] *= ramp.flip(0)
    return {"waveform": tone.reshape(1, 1, -1), "sample_rate": sample_rate}


def _placeholder_video(frame, title, hint):
    """拿一帧画面铺成 8 帧、8fps 的占位视频。"""
    images = _placeholder(frame, title, hint).repeat(8, 1, 1, 1)
    return InputImpl.VideoFromComponents(
        Types.VideoComponents(images=images, audio=None, frame_rate=Fraction(8)))


MARKER_IMAGE = os.path.join(PLACEHOLDER_DIR, "无效样例图.png")
MARKER_AUDIO = os.path.join(PLACEHOLDER_DIR, "无效音频.wav")
MARKER_VIDEO = os.path.join(PLACEHOLDER_DIR, "无效视频.mp4")


def _read_image(path):
    image = ImageOps.exif_transpose(Image.open(path)).convert("RGB")
    array = np.asarray(image, dtype=np.float32) / 255.0
    return torch.from_numpy(array).unsqueeze(0)


def _read_audio(path):
    waveform, sample_rate = load_audio_file(path)
    return {"waveform": waveform.unsqueeze(0), "sample_rate": sample_rate}


def _read_video(path):
    return InputImpl.VideoFromFile(path)


def _load_image(name):
    """把 input 目录里的图片读成 IMAGE 张量。"""
    return _read_image(folder_paths.get_annotated_filepath(name))


def _load_audio(name):
    """把 input 目录里的音频读成 AUDIO。"""
    return _read_audio(folder_paths.get_annotated_filepath(name))


def _load_video(name):
    """把 input 目录里的视频读成 VIDEO。"""
    return _read_video(folder_paths.get_annotated_filepath(name))


def _media(video):
    """一次解码，拿到 (IMAGE 帧批, AUDIO 或 None)。

    MiniMax H3 那一套节点的「视频」输入全是 IMAGE 帧批（ref_video_*、first_frame、
    last_frame、control_video），音轨则单独走 ref_video_audio_*，所以 VIDEO 要拆成
    这两样才接得上。
    """
    components = video.get_components()
    return components.images, components.audio


def _input_files(types):
    """input 目录里指定类型的文件名，和 core 的 Load* 节点保持同一套过滤规则。"""
    input_dir = folder_paths.get_input_directory()
    files = [f for f in os.listdir(input_dir) if os.path.isfile(os.path.join(input_dir, f))]
    return sorted(folder_paths.filter_files_content_types(files, types))


def _report(text, first, *values, ok=None):
    """first 是第一个布尔输出；ok 只决定节点上的颜色，默认和 first 一致。

    values 按节点 RETURN_TYPES 的顺序跟在 first 后面，2 个或 3 个都行。
    """
    return {"ui": {"text": [text], "ok": [first if ok is None else ok]}, "result": (first, *values)}


def _pixel_state(image_a, image_b, tolerance):
    """比较两组像素，返回 (是否一致, 不一致的说明)。"""
    if image_a.shape != image_b.shape:
        return False, f"尺寸 {tuple(image_a.shape)} vs {tuple(image_b.shape)}"
    diff = (image_a - image_b).abs().max(dim=-1).values
    # NaN 不能当成「没超过容差」放过去
    changed = (diff > tolerance) | torch.isnan(diff)
    if not bool(changed.any()):
        return True, ""
    count = int(changed.sum())
    percent = count / changed.numel() * 100
    # 差异极小时百分比会四舍五入成 0.00%，改用像素个数更直观
    scale = f"{percent:.2f}%" if percent >= 0.01 else f"{count}/{changed.numel()}"
    return False, f"{scale} 像素不同 · 最大差 {float(diff.max()) * 255:.1f}/255"


def _audio_state(audio_a, audio_b, tolerance):
    """比较两段音频，返回 (是否一致, 不一致的说明)。"""
    if audio_a is None and audio_b is None:
        return True, ""
    if audio_a is None or audio_b is None:
        return False, "一边有音轨、一边没有"
    if audio_a["sample_rate"] != audio_b["sample_rate"]:
        return False, f"采样率 {audio_a['sample_rate']} vs {audio_b['sample_rate']}"
    wave_a, wave_b = audio_a["waveform"], audio_b["waveform"]
    if wave_a.shape != wave_b.shape:
        return False, f"波形尺寸 {tuple(wave_a.shape)} vs {tuple(wave_b.shape)}"
    diff = (wave_a - wave_b).abs()
    if torch.isnan(diff).any() or bool((diff > tolerance).any()):
        return False, f"波形不同 · 最大差 {float(diff.nan_to_num().max()):.6f}"
    return True, ""


def _video_state(a, b, tolerance):
    """比较两组视频分量（VideoComponents），返回 (是否一致, 不一致的说明)。"""
    if a.frame_rate != b.frame_rate:
        return False, f"帧率 {float(a.frame_rate):g} vs {float(b.frame_rate):g}"
    ok, detail = _pixel_state(a.images, b.images, tolerance)
    if not ok:
        return False, f"画面 {detail}"
    if (a.alpha is None) != (b.alpha is None):
        return False, "一边有透明通道、一边没有"
    if a.alpha is not None:
        ok, detail = _pixel_state(a.alpha.unsqueeze(-1), b.alpha.unsqueeze(-1), tolerance)
        if not ok:
            return False, f"透明通道 {detail}"
    return _audio_state(a.audio, b.audio, tolerance)


def _compare(image_a, image_b, image_c, tolerance):
    """尺寸必须一致；像素差不超过 tolerance 才算一致，tolerance=0 就是逐位完全相同。"""
    ok, detail = _pixel_state(image_a, image_b, tolerance)
    if not ok:
        return _report(f"不一致 · {detail}", False, image_c, image_c)

    if tolerance == 0:
        text = f"完全一致 · {image_a.shape[1]}×{image_a.shape[2]}"
    else:
        text = f"容差 {tolerance} 内一致"
    placeholder = _placeholder(image_c, "图像一致 · 无效输入", "占位图，非真实输出，下游请忽略")
    return _report(text, True, None, placeholder)


class _ImageCompareBase:
    RETURN_TYPES = ("BOOLEAN", "IMAGE", "IMAGE")
    RETURN_NAMES = ("identical", "output_image", "safe_image")
    OUTPUT_TOOLTIPS = (
        "尺寸必须一致；每个像素的差都不超过 tolerance 才算 True，默认 0 即逐位完全相同。",
        "给能接受「没有图」的节点用，比如 LLM API 的 image 槽位、MiniMax 的 images 槽位："
        "一致时输出 None（下游当成没接图，LLM 只发文字、MiniMax 退化成纯文生图），不一致时输出 image_c。",
        "给不能接受「没有图」的节点用，比如 Save Image、Preview Image：不一致时输出 image_c，"
        "一致时输出一张写着「图像一致 · 无效输入」的占位图，永远是图像、不会是 None。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"


class ImageCompare_clh(_ImageCompareBase):
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_a": ("IMAGE", {
                    "tooltip": "基准图，和 image_b 逐像素比较"
                }),
                "image_b": ("IMAGE", {
                    "tooltip": "待比较图，和 image_a 逐像素比较"
                }),
                "image_c": ("IMAGE", {
                    "tooltip": "两张图不一致时输出的图；一致时 output_image 输出 None，safe_image 输出占位图（无效输入）"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    DESCRIPTION = (
        "两张图互相比对，判断是否完全一致。\n"
        "跟谁比 —— 另一个连线进来的图（image_b）。\n\n"
        "一致 → output_image 输出 None；不一致 → 输出 image_c。\n"
        "• output_image —— 给能接受「没有图」的节点（LLM API、MiniMax 的 images 槽位），"
        "一致时下游自动跳过，不浪费 token。\n"
        "• safe_image —— 给 Save Image、Preview Image 这类必须先拿到图的节点，"
        "一致时输出「图像一致 · 无效输入」占位图。\n\n"
        "尺寸或批次不同直接判为不一致；默认 tolerance=0，差 1/255 也算不一致。"
    )

    def compare(self, image_a, image_b, image_c, tolerance):
        return _compare(image_a, image_b, image_c, tolerance)


class ImageCompareRef_clh(_ImageCompareBase):
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image_a": ("IMAGE", {
                    "tooltip": "待比较的图，一般是从生成流程接进来的那张"
                }),
                "image_b": (_input_files(["image"]), {
                    "image_upload": True,
                    "tooltip": "内置参考图，从 input 目录选或直接上传；和 image_a 逐像素比较"
                }),
                "image_c": ("IMAGE", {
                    "tooltip": "两张图不一致时输出的图；一致时 output_image 输出 None，safe_image 输出占位图（无效输入）"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    DESCRIPTION = (
        "跟选定的参考文件比对，判断这次结果和上次比变了没有。\n"
        "跟谁比 —— 下拉里选的参考图（image_b，来自 input 目录，也可以直接上传）。\n\n"
        "一致 → output_image 输出 None；不一致 → 输出 image_c。\n"
        "• output_image —— 给能接受「没有图」的节点（LLM API、MiniMax 的 images 槽位），"
        "一致时下游自动跳过，不浪费 token。\n"
        "• safe_image —— 给 Save Image、Preview Image 这类必须先拿到图的节点，一致时输出占位图。\n\n"
        "尺寸或批次不同直接判为不一致；默认 tolerance=0，差 1/255 也算不一致。"
    )

    def compare(self, image_a, image_b, image_c, tolerance):
        return _compare(image_a, _load_image(image_b), image_c, tolerance)

    @classmethod
    def IS_CHANGED(cls, image_b, **kwargs):
        stat = os.stat(folder_paths.get_annotated_filepath(image_b))
        return f"{stat.st_mtime_ns}-{stat.st_size}"

    @classmethod
    def VALIDATE_INPUTS(cls, image_b):
        if not folder_paths.exists_annotated_filepath(image_b):
            return f"找不到图片: {image_b}"
        return True


class ImageSkip_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {
                    "tooltip": "待检查的图，和节点自带的无效标记逐像素比对"
                }),
                "image_out": ("IMAGE", {
                    "tooltip": "判定为有效时输出的图；判定为无效时 output_image 输出 None"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "IMAGE", "IMAGE")
    RETURN_NAMES = ("skip", "output_image", "safe_image")
    OUTPUT_TOOLTIPS = (
        "True 表示输入和节点自带的无效标记一致，这条线路应该跳过。",
        "跳过时输出 None（下游当成没接图），不跳过时输出 image_out。",
        "给不能接受「没有图」的节点用：跳过时输出一张写着「无效输入 · 已跳过」的占位图。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "判断要不要跳过这条线路，依据是输入是不是「无效标记」。\n"
        "跟谁比 —— 包里固定的无效样例图.png（32×32 纯灰图，灰度 128），不用选也不能改。\n\n"
        "是标记 → skip=True、output_image 输出 None（跳过）；否则 → 输出 image_out。\n"
        "• safe_image —— 给必须先拿到图的节点，跳过时输出「无效输入 · 已跳过」占位图。\n\n"
        "典型接法：Load Image → image，放大后的图 → image_out，输出接目标节点。"
    )

    def compare(self, image, image_out, tolerance):
        identical, _ = _pixel_state(image, _read_image(MARKER_IMAGE), tolerance)
        if identical:
            placeholder = _placeholder(image_out, "无效输入 · 已跳过", "输入与内置无效标记一致，下游请忽略")
            return _report("无效输入 · 已跳过", True, None, placeholder, ok=False)
        return _report("有效输入 · 正常输出", False, image_out, image_out, ok=True)


class AudioCompare_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "audio_a": ("AUDIO", {
                    "tooltip": "基准音频，和 audio_b 逐采样点比较"
                }),
                "audio_b": ("AUDIO", {
                    "tooltip": "待比较音频，和 audio_a 逐采样点比较"
                }),
                "audio_c": ("AUDIO", {
                    "tooltip": "两段音频不一致时输出的音频；一致时 output_audio 输出 None，safe_audio 输出提示音"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "AUDIO", "AUDIO")
    RETURN_NAMES = ("identical", "output_audio", "safe_audio")
    OUTPUT_TOOLTIPS = (
        "采样率、通道数、采样点个数和每个采样值都一致才为 True。",
        "给能接受「没有音频」的节点用：一致时输出 None，不一致时输出 audio_c。",
        "给不能接受「没有音频」的节点用，比如 Save Audio（收到 None 会直接报错）：不一致时输出 audio_c，"
        "一致时输出一段 0.3 秒的提示音，用来标记本次没有新音频。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "两段音频互相比对，判断是否完全一致。\n"
        "跟谁比 —— 另一个连线进来的音频（audio_b）。\n\n"
        "一致 → output_audio 输出 None；不一致 → 输出 audio_c。\n"
        "• output_audio —— 给能接受「没音频」的节点。\n"
        "• safe_audio —— 给 Save Audio 这类必须先拿到音频的节点，一致时输出 0.3 秒提示音。\n\n"
        "采样率、通道数或采样点个数不同直接判为不一致；默认 tolerance=0。"
    )

    def compare(self, audio_a, audio_b, audio_c, tolerance):
        ok, detail = _audio_state(audio_a, audio_b, tolerance)
        if not ok:
            return _report(f"不一致 · {detail}", False, audio_c, audio_c)

        if tolerance == 0:
            text = f"完全一致 · {audio_a['sample_rate']} Hz · {audio_a['waveform'].shape[-1]} 采样点"
        else:
            text = f"容差 {tolerance} 内一致"
        return _report(text, True, None, _placeholder_audio(audio_a["sample_rate"]))


class AudioCompareRef_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "audio_a": ("AUDIO", {
                    "tooltip": "待比较的音频，一般是从生成流程接进来的那段"
                }),
                "audio_b": (_input_files(["audio", "video"]), {
                    "audio_upload": True,
                    "tooltip": "内置参考音频，从 input 目录选或直接上传；和 audio_a 逐采样点比较"
                }),
                "audio_c": ("AUDIO", {
                    "tooltip": "两段音频不一致时输出的音频；一致时 output_audio 输出 None，safe_audio 输出提示音"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "AUDIO", "AUDIO")
    RETURN_NAMES = ("identical", "output_audio", "safe_audio")
    OUTPUT_TOOLTIPS = AudioCompare_clh.OUTPUT_TOOLTIPS
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "跟选定的参考文件比对，判断这次结果和上次比变了没有。\n"
        "跟谁比 —— 下拉里选的参考音频（audio_b，来自 input 目录，也可以直接上传）。\n\n"
        "一致 → output_audio 输出 None；不一致 → 输出 audio_c。\n"
        "• output_audio —— 给能接受「没音频」的节点。\n"
        "• safe_audio —— 给 Save Audio 这类必须先拿到音频的节点，一致时输出 0.3 秒提示音。\n\n"
        "采样率、通道数或采样点个数不同直接判为不一致；默认 tolerance=0。"
    )

    def compare(self, audio_a, audio_b, audio_c, tolerance):
        ok, detail = _audio_state(audio_a, _load_audio(audio_b), tolerance)
        if not ok:
            return _report(f"不一致 · {detail}", False, audio_c, audio_c)

        if tolerance == 0:
            text = f"完全一致 · {audio_a['sample_rate']} Hz · {audio_a['waveform'].shape[-1]} 采样点"
        else:
            text = f"容差 {tolerance} 内一致"
        return _report(text, True, None, _placeholder_audio(audio_a["sample_rate"]))

    @classmethod
    def IS_CHANGED(cls, audio_b, **kwargs):
        stat = os.stat(folder_paths.get_annotated_filepath(audio_b))
        return f"{stat.st_mtime_ns}-{stat.st_size}"

    @classmethod
    def VALIDATE_INPUTS(cls, audio_b):
        if not folder_paths.exists_annotated_filepath(audio_b):
            return f"找不到音频: {audio_b}"
        return True


class VideoCompare_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video_a": ("VIDEO", {
                    "tooltip": "基准视频，和 video_b 逐帧比较"
                }),
                "video_b": ("VIDEO", {
                    "tooltip": "待比较视频，和 video_a 逐帧比较"
                }),
                "video_c": ("VIDEO", {
                    "tooltip": "两段视频不一致时输出的视频；一致时 output_video 输出 None，safe_video 输出占位视频"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "VIDEO", "VIDEO", "IMAGE", "AUDIO")
    RETURN_NAMES = ("identical", "output_video", "safe_video", "video_frames", "video_audio")
    OUTPUT_TOOLTIPS = (
        "帧率、帧数、每帧像素、透明通道和音轨都一致才为 True。",
        "给能接受「没有视频」的节点用：一致时输出 None，不一致时输出 video_c。",
        "给不能接受「没有视频」的节点用：不一致时输出 video_c，"
        "一致时输出一段 8 帧的占位视频，写着「视频一致 · 无效输入」。",
        "把 video_c 拆成 IMAGE 帧批，接 MiniMax H3 的 ref_video_1/2/3、first_frame、last_frame、"
        "control_video（那些接口都是 IMAGE，VIDEO 直接连是红的）：一致时输出 None，不一致时输出帧。",
        "把 video_c 的音轨单独拆出来，接 H3 的 ref_video_audio_1/2/3；"
        "一致时、或原视频本来就没音轨时输出 None。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "两段视频互相比对，判断是否完全一致。\n"
        "跟谁比 —— 另一个连线进来的视频（video_b）。\n\n"
        "一致 → output_video 输出 None；不一致 → 输出 video_c。\n"
        "• output_video —— 给能接受「没视频」的节点。\n"
        "• safe_video —— 给不能接受「没有视频」的节点，一致时输出 8 帧占位视频。\n"
        "• video_frames / video_audio —— 把 video_c 拆成帧批和音轨，专门接 MiniMax H3 的 "
        "ref_video_* 和 ref_video_audio_*（H3 的「视频」输入是 IMAGE，不是 VIDEO）。\n\n"
        "帧率、帧数、每帧像素、透明通道、音轨全部一致才算一样；默认 tolerance=0。\n"
        "注意：比较会把两段视频都解码成帧张量，长视频比较吃内存和时间。"
    )

    def compare(self, video_a, video_b, video_c, tolerance):
        components_a = video_a.get_components()
        components_b = video_b.get_components()
        ok, detail = _video_state(components_a, components_b, tolerance)
        if not ok:
            frames, audio = _media(video_c)
            return _report(f"不一致 · {detail}", False, video_c, video_c, frames, audio)

        if tolerance == 0:
            count, height, width = components_a.images.shape[:3]
            text = f"完全一致 · {count} 帧 · {width}×{height}"
        else:
            text = f"容差 {tolerance} 内一致"
        placeholder = _placeholder_video(components_a.images[:1], "视频一致 · 无效输入", "占位视频，非真实输出，下游请忽略")
        return _report(text, True, None, placeholder, None, None)


class VideoCompareRef_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video_a": ("VIDEO", {
                    "tooltip": "待比较的视频，一般是从生成流程接进来的那段"
                }),
                "video_b": (_input_files(["video"]), {
                    "video_upload": True,
                    "tooltip": "内置参考视频，从 input 目录选或直接上传；和 video_a 逐帧比较"
                }),
                "video_c": ("VIDEO", {
                    "tooltip": "两段视频不一致时输出的视频；一致时 output_video 输出 None，safe_video 输出占位视频"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "VIDEO", "VIDEO", "IMAGE", "AUDIO")
    RETURN_NAMES = ("identical", "output_video", "safe_video", "video_frames", "video_audio")
    OUTPUT_TOOLTIPS = VideoCompare_clh.OUTPUT_TOOLTIPS
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "跟选定的参考文件比对，判断这次结果和上次比变了没有。\n"
        "跟谁比 —— 下拉里选的参考视频（video_b，来自 input 目录，也可以直接上传）。\n\n"
        "一致 → output_video 输出 None；不一致 → 输出 video_c。\n"
        "• output_video —— 给能接受「没视频」的节点。\n"
        "• safe_video —— 给不能接受「没有视频」的节点，一致时输出 8 帧占位视频。\n"
        "• video_frames / video_audio —— 把 video_c 拆成帧批和音轨，专门接 MiniMax H3 的 "
        "ref_video_* 和 ref_video_audio_*（H3 的「视频」输入是 IMAGE，不是 VIDEO）。\n\n"
        "帧率、帧数、每帧像素、透明通道、音轨全部一致才算一样；默认 tolerance=0。\n"
        "注意：比较会把两段视频都解码成帧张量。"
    )

    def compare(self, video_a, video_b, video_c, tolerance):
        components_a = video_a.get_components()
        ok, detail = _video_state(components_a, _load_video(video_b).get_components(), tolerance)
        if not ok:
            frames, audio = _media(video_c)
            return _report(f"不一致 · {detail}", False, video_c, video_c, frames, audio)

        if tolerance == 0:
            count, height, width = components_a.images.shape[:3]
            text = f"完全一致 · {count} 帧 · {width}×{height}"
        else:
            text = f"容差 {tolerance} 内一致"
        placeholder = _placeholder_video(components_a.images[:1], "视频一致 · 无效输入", "占位视频，非真实输出，下游请忽略")
        return _report(text, True, None, placeholder, None, None)

    @classmethod
    def IS_CHANGED(cls, video_b, **kwargs):
        stat = os.stat(folder_paths.get_annotated_filepath(video_b))
        return f"{stat.st_mtime_ns}-{stat.st_size}"

    @classmethod
    def VALIDATE_INPUTS(cls, video_b):
        if not folder_paths.exists_annotated_filepath(video_b):
            return f"找不到视频: {video_b}"
        return True


class AudioSkip_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "audio": ("AUDIO", {
                    "tooltip": "待检查的音频，和节点自带的无效标记逐采样点比对"
                }),
                "audio_out": ("AUDIO", {
                    "tooltip": "判定为有效时输出的音频；判定为无效时 output_audio 输出 None"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "AUDIO", "AUDIO")
    RETURN_NAMES = ("skip", "output_audio", "safe_audio")
    OUTPUT_TOOLTIPS = (
        "True 表示输入和节点自带的无效标记一致，这条线路应该跳过。",
        "跳过时输出 None（下游当成没接音频），不跳过时输出 audio_out。",
        "给不能接受「没有音频」的节点用：跳过时输出一段 0.3 秒的提示音。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "判断要不要跳过这条音频线路，依据是输入是不是「无效标记」。\n"
        "跟谁比 —— 包里固定的无效音频.wav（0.3 秒提示音），不用选也不能改。\n\n"
        "是标记 → skip=True、output_audio 输出 None（跳过）；否则 → 输出 audio_out。\n"
        "• safe_audio —— 给 Save Audio 这类必须先拿到音频的节点，跳过时输出 0.3 秒提示音。"
    )

    def compare(self, audio, audio_out, tolerance):
        identical, _ = _audio_state(audio, _read_audio(MARKER_AUDIO), tolerance)
        if identical:
            return _report("无效输入 · 已跳过", True, None, _placeholder_audio(audio["sample_rate"]), ok=False)
        return _report("有效输入 · 正常输出", False, audio_out, audio_out, ok=True)


class VideoSkip_clh:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "video": ("VIDEO", {
                    "tooltip": "待检查的视频，和节点自带的无效标记逐帧比对"
                }),
                "video_out": ("VIDEO", {
                    "tooltip": "判定为有效时输出的视频；判定为无效时 output_video 输出 None"
                }),
                "tolerance": TOLERANCE_INPUT,
            },
        }

    RETURN_TYPES = ("BOOLEAN", "VIDEO", "VIDEO", "IMAGE", "AUDIO")
    RETURN_NAMES = ("skip", "output_video", "safe_video", "video_frames", "video_audio")
    OUTPUT_TOOLTIPS = (
        "True 表示输入和节点自带的无效标记一致，这条线路应该跳过。",
        "跳过时输出 None（下游当成没接视频），不跳过时输出 video_out。",
        "给不能接受「没有视频」的节点用：跳过时输出一段 8 帧的占位视频。",
        "把 video_out 拆成 IMAGE 帧批，接 MiniMax H3 的 ref_video_1/2/3、first_frame、last_frame、"
        "control_video（那些接口都是 IMAGE，VIDEO 直接连是红的）：跳过时输出 None。",
        "把 video_out 的音轨单独拆出来，接 H3 的 ref_video_audio_1/2/3；跳过时、或没音轨时输出 None。",
    )
    FUNCTION = "compare"
    CATEGORY = "CLH Tool"
    DESCRIPTION = (
        "判断要不要跳过这条视频线路，依据是输入是不是「无效标记」。\n"
        "跟谁比 —— 包里固定的无效视频.mp4（8 帧占位视频），不用选也不能改。\n\n"
        "是标记 → skip=True、output_video 输出 None（跳过）；否则 → 输出 video_out。\n"
        "• safe_video —— 给不能接受「没有视频」的节点，跳过时输出 8 帧占位视频。\n"
        "• video_frames / video_audio —— 把 video_out 拆成帧批和音轨，专门接 MiniMax H3 的 "
        "ref_video_* 和 ref_video_audio_*（H3 的「视频」输入是 IMAGE，不是 VIDEO）；跳过时都输出 None。\n\n"
        "典型接法：Load Video → video，要往下传的视频 → video_out，"
        "video_frames / video_audio 分别接 H3 的 ref_video_1 / ref_video_audio_1。"
    )

    def compare(self, video, video_out, tolerance):
        components = video.get_components()
        identical, _ = _video_state(components, _read_video(MARKER_VIDEO).get_components(), tolerance)
        if identical:
            placeholder = _placeholder_video(components.images[:1], "无效输入 · 已跳过", "输入与内置无效标记一致，下游请忽略")
            return _report("无效输入 · 已跳过", True, None, placeholder, None, None, ok=False)
        frames, audio = _media(video_out)
        return _report("有效输入 · 正常输出", False, video_out, video_out, frames, audio, ok=True)


NODE_CLASS_MAPPINGS = {
    "ImageCompare_clh": ImageCompare_clh,
    "ImageCompareRef_clh": ImageCompareRef_clh,
    "ImageSkip_clh": ImageSkip_clh,
    "AudioCompare_clh": AudioCompare_clh,
    "AudioCompareRef_clh": AudioCompareRef_clh,
    "AudioSkip_clh": AudioSkip_clh,
    "VideoCompare_clh": VideoCompare_clh,
    "VideoCompareRef_clh": VideoCompareRef_clh,
    "VideoSkip_clh": VideoSkip_clh,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "ImageCompare_clh": "CLH 图像一致性比较",
    "ImageCompareRef_clh": "CLH 图像一致性比较（内置参考图）",
    "ImageSkip_clh": "CLH 图像无效输入跳过",
    "AudioCompare_clh": "CLH 音频一致性比较",
    "AudioCompareRef_clh": "CLH 音频一致性比较（内置参考音频）",
    "AudioSkip_clh": "CLH 音频无效输入跳过",
    "VideoCompare_clh": "CLH 视频一致性比较",
    "VideoCompareRef_clh": "CLH 视频一致性比较（内置参考视频）",
    "VideoSkip_clh": "CLH 视频无效输入跳过",
}
