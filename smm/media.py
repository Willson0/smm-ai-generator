import json
import math
from pathlib import Path
from shutil import which
from textwrap import fill
from urllib.parse import urlsplit

from PIL import Image, ImageDraw, ImageFont

from .process import run
from .providers import ServiceError, https_url


SOCIAL_HOSTS = {
    "tiktok.com", "www.tiktok.com", "m.tiktok.com", "vt.tiktok.com", "vm.tiktok.com",
    "instagram.com", "www.instagram.com", "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
}
EDITS = {
    "hook": "Хук на экране · нормализация звука",
    "clean": "Чистый кадр · нормализация звука",
    "mute": "Без звука · чистый кадр",
}
CUT_STYLES = {
    "dynamic": "Динамичный ритм",
    "natural": "Естественный кадр",
    "product": "Акцент на продукте",
}
# Each profile pairs a restrained grade with crop width and timed reframing intervals.
CUT_PROFILES = {
    "dynamic": ("eq=contrast=1.045:saturation=1.045", 984, ((0.23, 0.46), (0.73, 1))),
    "natural": ("eq=contrast=1.02:saturation=1.025", 1026, ((0.34, 0.65),)),
    "product": ("eq=contrast=1.03:saturation=1.03,unsharp=5:5:0.22:5:5:0", 972, ((0.58, 1),)),
}
FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)
SAFE_INPUT = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,image2,jpeg_pipe,png_pipe,webp_pipe,gif",
              "-i"]
SAFE_AUDIO_INPUT = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mp3,wav,aac,mov,ogg,flac", "-i"]


def font_path(configured):
    for filename in (configured,) if configured else FONT_PATHS:
        if Path(filename).is_file():
            return Path(filename).resolve()
    raise ServiceError("Установите шрифт DejaVu Sans либо укажите EDIT_FONT.")


async def ffmpeg(workspace, *args):
    return await run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y", *args],
        cwd=workspace, timeout=300, discard=True, log_stderr=True,
    )


async def probe(workspace, filename):
    output = await run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height",
         "-of", "json", *SAFE_INPUT, filename], cwd=workspace, timeout=25, log_stderr=True,
    )
    info = json.loads(output)
    if not any(stream["codec_type"] == "video" for stream in info.get("streams", [])):
        raise ServiceError("В файле нет видеодорожки или изображения.")
    return info


async def social_media(url, workspace):
    if not https_url(url) or urlsplit(url).hostname not in SOCIAL_HOSTS:
        return None
    js_runtime = ["--js-runtimes", "node"] if which("node") else []
    try:
        await run(
            ["yt-dlp", *js_runtime, "--ignore-config", "--no-playlist", "--no-cache-dir",
             "--use-extractors", r"youtube,tiktok,vm\.tiktok,instagram",
             "--match-filter", "!is_live & duration <= 180", "--max-filesize", "60M",
             "--socket-timeout", "18", "--retries", "1",
             "-f", "b[ext=mp4][height<=1080]/bv[ext=mp4][height<=1080]+ba[ext=m4a]",
             "--merge-output-format", "mp4", "-o", "social.%(ext)s", "--", url],
            cwd=workspace, timeout=100, discard=True,
        )
    except ServiceError:
        return None
    path = workspace / "social.mp4"
    return path if path.is_file() else None


async def prepare_reference(workspace, source, kind):
    info = await probe(workspace, source.name)
    if kind == "image":
        await ffmpeg(workspace, *SAFE_INPUT, source.name, "-frames:v", "1", "-vf",
                     "scale=720:1280:force_original_aspect_ratio=decrease,pad=720:1280:(ow-iw)/2:(oh-ih)/2,setsar=1",
                     "-update", "1", "reference.jpg")
        return workspace / "reference.jpg", [workspace / "reference.jpg"]
    length = float(info.get("format", {}).get("duration", 0))
    if length < 2:
        raise ServiceError("Для видеореференса пришлите ролик длительностью от 2 секунд.")
    await ffmpeg(workspace, *SAFE_INPUT, source.name, "-t", "8", "-vf",
                 "scale=540:960:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                 "pad=540:960:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30",
                 "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                 "-b:v", "1800k", "-maxrate", "2300k", "-bufsize", "2500k",
                 "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "reference.mp4")
    frames = []
    for index, ratio in enumerate((0.08, 0.35, 0.65, 0.9), 1):
        name = f"frame-{index}.jpg"
        await ffmpeg(workspace, "-ss", str(min(length, 8) * ratio), *SAFE_INPUT, "reference.mp4",
                     "-frames:v", "1", "-vf", "scale=360:-2", "-update", "1", name)
        if (workspace / name).is_file():
            frames.append(workspace / name)
    return workspace / "reference.mp4", frames


def hook_image(path, text, font_path, max_width=920):
    label = fill(" ".join(text.split()), 24)
    font = ImageFont.truetype(str(font_path), size=62)
    probe_image = Image.new("RGBA", (1, 1))
    measure = ImageDraw.Draw(probe_image)
    left, top, right, bottom = measure.multiline_textbbox((0, 0), label, font=font, spacing=10, align="center")
    if right - left > max_width:
        font = ImageFont.truetype(str(font_path), size=int(62 * max_width / (right - left)))
        left, top, right, bottom = measure.multiline_textbbox((0, 0), label, font=font, spacing=10, align="center")
    # Centered multiline text can have fractional bounds. Round outward to keep all glyphs.
    left, top = math.floor(left), math.floor(top)
    right, bottom = math.ceil(right), math.ceil(bottom)
    padding = 22
    image = Image.new("RGBA", (right - left + padding * 2, bottom - top + padding * 2))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, image.width - 1, image.height - 1), radius=16, fill=(0, 0, 0, 174))
    draw.multiline_text((padding - left, padding - top), label, font=font, fill="white", spacing=10, align="center")
    image.save(path)


def video_graph(filters, profile, seconds):
    grade, crop, intervals = CUT_PROFILES[profile]
    height = crop * 16 // 9
    height -= height % 2
    spots = "+".join(f"between(t,{start * seconds:.3f},{end * seconds:.3f})" for start, end in intervals)
    return [
        f"[0:v]{','.join([*filters, grade])},split[wide][detail]",
        f"[detail]crop={crop}:{height},scale=1080:1920[close]",
        f"[wide][close]overlay=enable='{spots}'[cut]",
    ]


async def voice_duration(workspace):
    output = await run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", *SAFE_AUDIO_INPUT, "voice.mp3"],
        cwd=workspace, timeout=25, log_stderr=True,
    )
    try:
        seconds = float(output.strip())
    except ValueError:
        raise ServiceError("Не удалось определить длину русской озвучки.") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise ServiceError("Не удалось определить длину русской озвучки.")
    return seconds


async def edit_video(workspace, destination, variant, edit, font, *, with_voice=False):
    info = await probe(workspace, "generated.mp4")
    try:
        seconds = float(info.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        seconds = 0
    if not math.isfinite(seconds) or seconds <= 0:
        raise ServiceError("Не удалось определить длительность сгенерированного MP4.")
    start = min(variant["trim_start"], seconds * 0.15)
    end = min(variant["trim_end"], seconds * 0.15)
    filters = [
        "scale=1080:1920:force_original_aspect_ratio=increase:force_divisible_by=2",
        "crop=1080:1920", "setsar=1", "fps=30",
    ]
    seconds_out = seconds - start - end
    args = ["-ss", str(start), *SAFE_INPUT, "generated.mp4"]
    profile = variant.get("style")
    graph = video_graph(filters, profile, seconds_out) if profile in CUT_PROFILES else []
    video_out = "[cut]" if graph else "[0:v]"
    input_index = 1
    if edit == "hook":
        for name, copy, begin, until, position in (
            ("hook", variant["overlay"], 0, min(2.7, seconds_out * 0.4) if profile else 2.7, "0.19"),
            ("payoff", variant.get("payoff", ""), seconds_out * 0.67, seconds_out, "0.62"),
        ):
            if not copy.strip():
                continue
            if not graph:
                graph.append(f"[0:v]{','.join(filters)}[portrait]")
                video_out = "[portrait]"
            hook_image(workspace / f"{name}.png", copy, font, max_width=780 if profile else 920)
            args.extend((*SAFE_INPUT, f"{name}.png"))
            graph.append(f"{video_out}[{input_index}:v]overlay=x=(W-w)*0.43:y=H*{position}:"
                         f"enable='between(t,{begin:.3f},{until:.3f})'[{name}]")
            video_out = f"[{name}]"
            input_index += 1
    has_audio = any(stream["codec_type"] == "audio" for stream in info["streams"])
    if with_voice:
        speed = max(1, (await voice_duration(workspace)) / max(0.1, seconds_out - 0.22))
        args.extend((*SAFE_AUDIO_INPUT, "voice.mp3"))
        graph.append(f"[{input_index}:a]atempo={speed:.5f},adelay=120:all=1,apad[voice]")
        if has_audio and variant["audio"]:
            graph.extend(("[0:a:0]volume=0.25,apad[ambience]",
                          "[voice][ambience]amix=inputs=2:normalize=0,loudnorm=I=-16:TP=-1.5:LRA=11[sound]"))
        else:
            graph.append("[voice]loudnorm=I=-16:TP=-1.5:LRA=11[sound]")
    if graph:
        args.extend(("-filter_complex", ";".join(graph)))
    if video_out == "[0:v]":
        args.extend(("-map", "0:v:0", "-vf", ",".join(filters)))
    else:
        args.extend(("-map", video_out))
    args.extend(("-t", str(seconds_out), "-c:v", "libx264", "-preset", "fast",
                 "-crf", "18" if profile else "19", "-pix_fmt", "yuv420p", "-movflags", "+faststart"))
    if with_voice:
        args.extend(("-map", "[sound]", "-c:a", "aac", "-b:a", "160k", "-ar", "48000"))
    elif edit != "mute" and has_audio and ("voiceover" not in variant or variant["audio"]):
        args.extend(("-map", "0:a:0", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                     "-c:a", "aac", "-b:a", "160k", "-ar", "48000"))
    await ffmpeg(workspace, *args, "edited.mp4")
    await ffmpeg(workspace, *SAFE_INPUT, "edited.mp4", "-frames:v", "1", "-vf", "scale=540:-2",
                 "-update", "1", "poster.jpg")
    edited_info = await probe(workspace, "edited.mp4")
    (workspace / "edited.mp4").replace(destination / "video.mp4")
    (workspace / "poster.jpg").replace(destination / "poster.jpg")
    return {"seconds": round(float(edited_info["format"]["duration"]), 2),
            "bytes": (destination / "video.mp4").stat().st_size,
            "audio": any(stream["codec_type"] == "audio" for stream in edited_info["streams"]),
            "voiceover": with_voice,
            "trim_start": round(start, 2), "trim_end": round(end, 2)}
