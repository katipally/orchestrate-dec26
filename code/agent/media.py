import base64
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .data import DATASET, _rows
from .llm import CACHE_DIR, VISION_MODEL, call, disk_cached, response_text

PROMPT_VERSION = "v2"
MAX_EDGE = int(os.environ.get("MAX_EDGE") or 640)
MAX_FRAMES = int(os.environ.get("MAX_FRAMES") or 100)
MAX_CAROUSEL_IMAGES = int(os.environ.get("MAX_CAROUSEL_IMAGES") or 10)
MAX_IMAGE_BYTES = 4_500_000  # the API caps one image at 5 MB

PROMPT = """You are an OCR and creative-inspection tool for ad media. Describe only what is visible. Do not recommend anything.
- Transcribe every piece of on-screen text verbatim, with its original spelling, casing and language. Never guess hidden, cropped or unreadable text: copy what is readable and write "[unreadable]" or "[cut off]" for the rest.
- If unsure about any fact, say so inside that field, for example "(uncertain)".
- approx_y_pct is the vertical position of the text, 0 at the top edge and 100 at the bottom edge of the frame.
- Use empty lists or empty strings when a field has nothing."""
VIDEO_PROMPT = """The video frames below are labeled with their timestamp. Frames are sampled every {step:g} s plus the last frame, so describe only what the frames show and use only these timestamps, copied exactly as mm:ss.ss. A scene or text that changes between two frames starts at the later frame.
- Burned-in non-speech tags such as "[FUNKY MUSIC]" or "[HAPPY MUSIC]" go only in sound_tags, never in ocr_lines or on_screen_text.
- Spoken words are not audible to you, so transcribe only text you can see."""
CAROUSEL_PROMPT = "These {n} images are the slides of one carousel ad, in order. Describe the ad as a whole, keep each line's text exactly as shown, and read slides in order."


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(description="Verbatim text of one line or text block")
    region: Literal["top", "middle", "bottom"]
    approx_y_pct: int = Field(description="Vertical position, 0 top to 100 bottom")


class VideoLine(Line):
    first_seen_t: str = Field(description="mm:ss.ss of the first frame where this line is visible")


class Beat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    t_start: str = Field(description="mm:ss.ss of the first frame of this scene")
    t_end: str = Field(description="mm:ss.ss of the last frame of this scene")
    scene: str = Field(description="What is shown and what happens")
    on_screen_text: str = Field(description="Verbatim text visible in this scene, without sound tags, or empty")


class ImageFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ocr_lines: list[Line]
    prices_offers: list[str] = Field(description="Prices, discounts and offer terms, verbatim")
    places_addresses: list[str] = Field(description="Addresses, cities, store or place names, verbatim")
    products_models: list[str] = Field(description="Products, models or SKUs shown or named")
    language: str = Field(description="Language(s) of the on-screen text")
    brand_logos: list[str] = Field(description="Brands and logos visible")
    cta_text: list[str] = Field(description="Call-to-action text such as a button or line, verbatim")
    fine_print: list[str] = Field(description="Legal, safety or disclaimer text, verbatim")
    people_scene: str = Field(description="People, setting and main visual")
    framing_notes: str = Field(description="What sits in the top versus the bottom of the frame, and anything near the edges")


class VideoFacts(ImageFacts):
    ocr_lines: list[VideoLine]
    timeline: list[Beat]
    captions_burned_in: bool = Field(description="True if spoken or key content is shown as burned-in captions or text, so it works muted")
    sound_tags: list[str] = Field(description="Burned-in non-speech tags such as [FUNKY MUSIC], verbatim, each listed once")
    first_app_ui_or_product_in_use_t: str | None = Field(description="mm:ss.ss of the first frame where an app screen, or the product being used, is clearly shown; ignore lifestyle, packaging-only or drink-only shots; null if never")
    cta_first_shown_t: str | None = Field(description="mm:ss.ss of the first frame with a call to action: a button, or text telling the viewer to act (order, download, shop, learn more); null if none")


def _stamp(t):
    return f"{int(t // 60):02d}:{t % 60:05.2f}"


def _tool(name):
    path = os.environ.get(name.upper()) or shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} not found on PATH. Install ffmpeg or set the {name.upper()} environment variable to its full path.")
    return path


def _run(tool, *args):
    return subprocess.run((_tool(tool), *args), check=True, capture_output=True).stdout


def _frame(path, t):
    seek = ("-sseof", "-0.2") if t is None else ("-ss", f"{t:.3f}")
    return _run("ffmpeg", "-v", "error", *seek, "-i", str(path), "-frames:v", "1",
                "-vf", f"scale='min({MAX_EDGE},iw)':'min({MAX_EDGE},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
                "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "2", "-")


def _image_block(data, media_type="image/jpeg"):
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64.b64encode(data).decode()}}


def _sniff(data):
    """Image media type from the magic bytes, or None when the file is not a still image."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"


def _still_block(path):
    """One image block. Stills over MAX_EDGE or the API size cap are downscaled through ffmpeg."""
    data = path.read_bytes()
    media_type = _sniff(data)
    if media_type is None:
        raise ValueError(f"{path.name} is not a supported image")
    try:
        width, height = map(int, _run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                      "stream=width,height", "-of", "csv=p=0", str(path)).split(b",")[:2])
    except (RuntimeError, subprocess.CalledProcessError, ValueError):
        width = height = 0  # no ffprobe or unreadable dimensions: send the file as is unless it is too large
    if max(width, height) > MAX_EDGE or len(data) > MAX_IMAGE_BYTES:
        return _image_block(_frame(path, 0))
    return _image_block(data, media_type)


def _video_content(path):
    info = json.loads(_run("ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(path)))
    duration = float(info["format"]["duration"])
    step = max(0.5, duration / MAX_FRAMES)
    times = [i * step + step / 2 for i in range(int(duration / step))] or [0.0]
    frames = [(t, t) for t in times]
    if duration - times[-1] > 0.1:
        frames.append((None, max(duration - 0.1, 0.0)))
    content, labels = [{"type": "text", "text": f"{VIDEO_PROMPT.format(step=round(step, 2))}\nDuration: {duration:.1f}s."}], []
    for seek, label in frames:
        try:
            image = _image_block(_frame(path, seek))
        except subprocess.CalledProcessError:
            continue
        content += [{"type": "text", "text": f"t={_stamp(label)}"}, image]
        labels.append(_stamp(label))
    if not labels:
        raise RuntimeError(f"{path.name}: no frame could be extracted")
    meta = {"kind": "video", "duration_s": round(duration, 2),
            "has_audio_stream": any(s["codec_type"] == "audio" for s in info["streams"]), "frames_at": labels}
    return content, meta, VideoFacts


def _describe(paths, case_id):
    if len(paths) == 1 and _sniff(paths[0].read_bytes()) is None:
        content, meta, facts = _video_content(paths[0])
    else:
        content = [_still_block(p) for p in paths]
        if len(paths) > 1:
            content.insert(0, {"type": "text", "text": CAROUSEL_PROMPT.format(n=len(paths))})
        meta, facts = {"kind": "image"} if len(paths) == 1 else {"kind": "carousel", "images": len(paths)}, ImageFacts
    schema = facts.model_json_schema()
    response = call([{"role": "user", "content": [{"type": "text", "text": PROMPT}, *content]}], model=VISION_MODEL,
                    purpose="vision", case_id=case_id, max_tokens=8000, cache=False,
                    output_config={"format": {"type": "json_schema", "schema": schema}})
    if response.stop_reason != "end_turn":
        raise RuntimeError(f"{case_id}: stop_reason={response.stop_reason}")
    return json.dumps({**meta, **facts.model_validate_json(response_text(response)).model_dump()}, ensure_ascii=False)


def describe_media(media_path):
    """Structured observation of one image, video or carousel (newline-separated paths relative to dataset/ or absolute).

    Cached on disk by file hash. Entries made before the cache key carried the settings stay valid for single files.
    """
    paths = [DATASET / p for p in media_path.splitlines() if p.strip()][:MAX_CAROUSEL_IMAGES]
    if not paths:
        raise ValueError("media_path is empty")
    digests = [hashlib.sha256(p.read_bytes()).hexdigest() for p in paths]
    settings = json.dumps([sorted(digests), MAX_EDGE, MAX_FRAMES, VISION_MODEL])
    cache = CACHE_DIR / f"media_{PROMPT_VERSION}_{digests[0]}.json"
    if len(paths) > 1 or not cache.exists():
        cache = CACHE_DIR / f"media_{PROMPT_VERSION}_{hashlib.sha256(settings.encode()).hexdigest()}.json"
    case_id = f"media:{paths[0].name}"
    return json.loads(disk_cached(cache, lambda: _describe(paths, case_id), model=VISION_MODEL, purpose="vision", case_id=case_id))


def media_facts_for_ad(ad_id):
    ad = _rows("SELECT ad_copy AS copy, cta, media_path FROM ads WHERE ad_id=?", (ad_id,))[0]
    media = describe_media(ad["media_path"]) if ad["media_path"] else None
    return {"ad_id": ad_id, "copy": ad["copy"], "cta": ad["cta"], "media": media}
