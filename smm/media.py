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
FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)
SAFE_INPUT = ["-protocol_whitelist", "file,pipe", "-format_whitelist", "mov,matroska,image2,jpeg_pipe,png_pipe,webp_pipe,gif",
              "-i"]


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


def hook_image(path, text, font_path):
    label = fill(" ".join(text.split()), 24)
    font = ImageFont.truetype(str(font_path), size=62)
    probe_image = Image.new("RGBA", (1, 1))
    measure = ImageDraw.Draw(probe_image)
    left, top, right, bottom = measure.multiline_textbbox((0, 0), label, font=font, spacing=10, align="center")
    if right - left > 920:
        font = ImageFont.truetype(str(font_path), size=int(62 * 920 / (right - left)))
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


async def edit_video(workspace, destination, variant, edit, font):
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
    args = ["-ss", str(start), *SAFE_INPUT, "generated.mp4"]
    if edit == "hook" and variant["overlay"].strip():
        hook_image(workspace / "hook.png", variant["overlay"], font)
        graph = (
            f"[0:v]{','.join(filters)}[portrait];"
            "[portrait][1:v]overlay=x=(W-w)/2:y=H*0.19:enable='lt(t,2.7)'[video]"
        )
        args.extend((*SAFE_INPUT, "hook.png", "-filter_complex", graph, "-map", "[video]"))
    else:
        args.extend(("-map", "0:v:0", "-vf", ",".join(filters)))
    args.extend(("-t", str(seconds - start - end), "-c:v", "libx264", "-preset", "fast",
                 "-crf", "19", "-pix_fmt", "yuv420p", "-movflags", "+faststart"))
    if edit != "mute" and any(stream["codec_type"] == "audio" for stream in info["streams"]):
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
            "trim_start": round(start, 2), "trim_end": round(end, 2)}
