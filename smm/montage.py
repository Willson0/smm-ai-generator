import asyncio
import json
import math

from PIL import Image, ImageOps

from .media import SAFE_AUDIO_INPUT, SAFE_INPUT, ffmpeg, hook_image
from .process import run
from .providers import ServiceError


CANVASES = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080), "4:5": (1080, 1350)}
GRADES = {"none": "", "warm": ",colorbalance=rs=.045:bs=-.045", "cool": ",colorbalance=rs=-.035:bs=.04",
          "mono": ",hue=s=0", "vivid": ",eq=contrast=1.05:saturation=1.15"}
MAX_MONTAGE_SECONDS = 180
MAX_CLIPS = 24
STUDIO_INPUT = ["-protocol_whitelist", "file,pipe", "-format_whitelist",
                "mov,matroska,image2,jpeg_pipe,png_pipe,webp_pipe,gif,mp3,wav,aac,ogg,flac", "-i"]


async def inspect(workspace, path, *, audio=False, result=False):
    flags = STUDIO_INPUT if result else SAFE_AUDIO_INPUT if audio else SAFE_INPUT
    data = await run(
        ["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration:stream=codec_type,codec_name,width,height",
         "-of", "json", *flags, str(path)],
        cwd=workspace, timeout=25, log_stderr=True,
    )
    return json.loads(data)


def duration_of(info):
    try:
        duration = float(info["format"]["duration"])
        return duration if math.isfinite(duration) and duration > 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def contact_sheet(frames, output):
    sheet = Image.new("RGB", (320 * len(frames), 320))
    for index, frame in enumerate(frames):
        with Image.open(frame) as source:
            tile = ImageOps.pad(source.convert("RGB"), (320, 320), color="#101010")
            sheet.paste(tile, (index * 320, 0))
    sheet.save(output, quality=86)


async def inventory(workspace, materials, paths):
    entries, images = [], []
    for index, (material, path) in enumerate(zip(materials, paths, strict=True), 1):
        try:
            kind = material["kind"]
            info = await inspect(workspace, path, audio=kind == "audio")
            audio = any(item["codec_type"] == "audio" for item in info["streams"])
            video = next((item for item in info["streams"] if item["codec_type"] == "video"), None)
            seconds = None if kind == "image" else duration_of(info)
            if (kind == "audio" and not audio) or (kind != "audio" and not video) or (kind != "image" and not seconds):
                raise ServiceError("Неверный формат материала.")
            entry = {"id": index, "kind": kind, "filename": material["name"], "duration": seconds, "audio": audio}
            if kind != "audio":
                times = [round(seconds * portion, 3) for portion in (0.08, 0.30, 0.52, 0.74, 0.92)] if seconds else [0]
                frames = []
                for number, moment in enumerate(times):
                    frame = workspace / f"take-{index}-{number}.jpg"
                    seek = ("-ss", str(moment)) if seconds else ()
                    await ffmpeg(workspace, *seek, *SAFE_INPUT, str(path), "-frames:v", "1",
                                 "-vf", "scale=320:320:force_original_aspect_ratio=decrease:force_divisible_by=2",
                                 "-update", "1", str(frame))
                    if frame.is_file():
                        frames.append((moment, frame))
                if not frames:
                    raise ServiceError("Не удалось извлечь кадры.")
                preview = workspace / f"preview-{index}.jpg"
                await asyncio.to_thread(contact_sheet, [frame for _, frame in frames], preview)
                images.append(preview)
                entry.update(image=len(images), sample_times=[moment for moment, _ in frames])
            entries.append(entry)
        except (ServiceError, KeyError, TypeError, ValueError):
            raise ServiceError(f"Материал №{index} не читается. Подойдут MP4, MOV, WebM, JPG, PNG, MP3, WAV, M4A, OGG и FLAC.") from None
    return entries, images


def number(value, lower, upper):
    if type(value) not in (int, float) or not lower <= value <= upper:
        raise ValueError("number out of range")
    return round(value, 3)


def validate_plan(plan, entries):
    try:
        lookup = {item["id"]: item for item in entries}
        if (plan["aspect"] not in CANVASES or not 1 <= len(plan["clips"]) <= MAX_CLIPS
                or len(plan["tracks"]) > 8 or len(plan["cards"]) > 24):
            raise ValueError
        total, clips, tracks, cards = 0, [], [], []
        for clip in plan["clips"]:
            source = lookup[clip["source"]]
            if source["kind"] not in {"image", "video"} or clip["fit"] not in {"fill", "contain"}:
                raise ValueError
            if clip["grade"] not in GRADES or clip["transition"] not in {"cut", "fade"}:
                raise ValueError
            start = number(clip["start"], 0, (source["duration"] or 0))
            # Codex may round a source duration to a nearby frame.
            limit = source["duration"] if source["kind"] == "video" else 30
            end = min(limit, number(clip["end"], start + 0.2, limit + 0.1))
            speed = number(clip["speed"], 0.5, 2)
            frames = round((end - start) / speed * 30)
            if frames < 6:
                raise ValueError
            total += frames / 30
            clips.append({**clip, "start": start, "end": end, "frames": frames, "speed": speed,
                          "volume": number(clip["volume"], 0, 2)})
        if total > MAX_MONTAGE_SECONDS:
            raise ValueError
        for track in plan["tracks"]:
            source = lookup[track["source"]]
            if not source["audio"] or not source["duration"]:
                raise ValueError
            start = number(track["start"], 0, source["duration"] - 0.2)
            at = number(track["at"], 0, total - 0.2)
            end = min(source["duration"], number(track["end"], start + 0.2, source["duration"] + 0.1), start + total - at)
            tracks.append({**track, "start": start, "end": end, "at": at,
                           "volume": number(track["volume"], 0, 2), "fade": number(track["fade"], 0, 3)})
        for card in plan["cards"]:
            start = number(card["start"], 0, total - 0.15)
            end = min(total, number(card["end"], start + 0.15, total + 0.1))
            if card["position"] not in {"top", "center", "bottom"} or not 1 <= len(card["text"].strip()) <= 160:
                raise ValueError
            cards.append({**card, "start": start, "end": end})
        return {"aspect": plan["aspect"], "clips": clips, "tracks": tracks, "cards": cards, "duration": round(total, 3),
                "note": plan["note"][:500]}
    except (KeyError, TypeError, ValueError, OverflowError):
        raise ServiceError("В плане монтажа есть недоступный материал или неверный таймкод.") from None


async def render_montage(workspace, destination, materials, paths, plan, font):
    dimensions = CANVASES[plan["aspect"]]
    width, height = dimensions
    inputs, filters, segments = [], [], []

    def add_input(path, flags, *options):
        inputs.append((*options, "-threads", "2", *flags, str(path)))
        return len(inputs) - 1

    for clip in plan["clips"]:
        slot = clip["source"] - 1
        source = materials[slot]
        still = source["kind"] == "image"
        start, end, speed = clip["start"], clip["end"], clip["speed"]
        length = clip["frames"] / 30
        index = add_input(paths[slot], SAFE_INPUT, *(() if still else ("-ss", str(start))))
        resize = ("increase", f"crop={width}:{height}") if clip["fit"] == "fill" else (
            "decrease", f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
        fade = ""
        if clip["transition"] == "fade":
            seconds = min(0.35, length / 3)
            fade = f",fade=t=in:st=0:d={seconds:.4f},fade=t=out:st={length - seconds:.4f}:d={seconds:.4f}"
        filters.append(
            f"[{index}:v:0]trim=duration={end - start:.4f},setpts=(PTS-STARTPTS)/{speed},"
            f"scale={width}:{height}:force_original_aspect_ratio={resize[0]}:force_divisible_by=2,{resize[1]},"
            f"setsar=1,fps=30,tpad=stop_mode=clone:stop_duration={length:.4f},"
            f"trim=end_frame={clip['frames']},format=yuv420p{GRADES[clip['grade']]}{fade}[v{index}]"
        )
        audio = "anullsrc=r=48000:cl=stereo"
        if source["audio"] and clip["volume"]:
            audio = (f"[{index}:a:0]atrim=duration={end - start:.4f},asetpts=PTS-STARTPTS,atempo={speed},"
                     f"volume={clip['volume']},aformat=sample_rates=48000:channel_layouts=stereo,apad")
        filters.append(f"{audio},atrim=duration={length:.6f}[a{index}]")
        segments.append(f"[v{index}][a{index}]")
    filters.append(f"{''.join(segments)}concat=n={len(segments)}:v=1:a=1[basev][basea]")
    mix = ["[basea]"]
    for track in plan["tracks"]:
        slot = track["source"] - 1
        flags = SAFE_AUDIO_INPUT if materials[slot]["kind"] == "audio" else SAFE_INPUT
        index = add_input(paths[slot], flags, "-ss", str(track["start"]))
        duration = track["end"] - track["start"]
        fade = min(track["fade"], duration / 2)
        fades = f",afade=t=in:d={fade:.4f},afade=t=out:st={duration - fade:.4f}:d={fade:.4f}" if fade else ""
        filters.append(f"[{index}:a:0]atrim=duration={duration:.4f},asetpts=PTS-STARTPTS,"
                       f"aformat=sample_rates=48000:channel_layouts=stereo,volume={track['volume']}{fades},"
                       f"adelay={round(track['at'] * 1000)}:all=1[track{index}]")
        mix.append(f"[track{index}]")
    if len(mix) > 1:
        filters.append(f"{''.join(mix)}amix=inputs={len(mix)}:duration=first:normalize=0,alimiter=limit=0.95[audio]")
    last = "basev"
    positions = {"top": "H*.10", "center": "(H-h)/2", "bottom": "H*.82-h"}
    for number, card in enumerate(plan["cards"]):
        path = workspace / f"montage-card-{number}.png"
        await asyncio.to_thread(hook_image, path, card["text"], font, int(width * 0.78))
        index = add_input(path, SAFE_INPUT)
        filters.append(f"[{last}][{index}:v:0]overlay=(W-w)/2:{positions[card['position']]}:"
                       f"enable='between(t,{card['start']},{card['end']})'[card{index}]")
        last = f"card{index}"
    output = destination / "video.tmp.mp4"
    await ffmpeg(workspace, *(arg for item in inputs for arg in item), "-filter_complex_threads", "2",
                 "-filter_complex", ";".join(filters), "-map", f"[{last}]", "-map", "[audio]" if len(mix) > 1 else "[basea]",
                 "-t", str(plan["duration"]), "-c:v", "libx264", "-threads:v", "2", "-preset", "fast", "-crf", "17",
                 "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(output))
    output.replace(destination / "video.mp4")
