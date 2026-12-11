import json
import math
import random
import re
import subprocess
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont
from caption_generator import CAPTION_STYLES, generate_caption_data

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
MUSIC_DIR = BASE_DIR / "assets" / "music"
FONTS_DIR = BASE_DIR / "fonts"

SHORTS_WIDTH = 1080
SHORTS_HEIGHT = 1920
DOCUMENTARY_WIDTH = 1920
DOCUMENTARY_HEIGHT = 1080

FPS = 24
TRANSITION = 0.85
MAX_ZOOM = 1.06

MUSIC_VOLUME = 0.12
VIDEO_CRF = 23
VIDEO_PRESET = "medium"
MAX_VIDEOS_PER_RUN = 3

OVERLAY_MARKER = "kids_audio_synced_edge_boundaries_v7"
MUSIC_EXTENSIONS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}


def get_video_dimensions(data):
    if str(data.get("aspect_ratio", "9:16")).strip() == "16:9":
        return DOCUMENTARY_WIDTH, DOCUMENTARY_HEIGHT
    return SHORTS_WIDTH, SHORTS_HEIGHT


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    temp_path = path.with_suffix(".tmp")
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    temp_path.replace(path)


def run_command(command):
    result = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-5000:])
    return result


def get_audio_duration(audio_path):
    result = run_command([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
    ])
    try:
        duration = float(result.stdout.strip())
    except (ValueError, TypeError):
        result = run_command([
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(audio_path),
        ])
        duration = float(result.stdout.strip())

    if duration <= 0:
        raise RuntimeError("Voiceover has an invalid duration.")
    return duration


def get_video_duration(video_path):
    result = run_command([
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
    ])
    return float(result.stdout.strip())


def has_audio_stream(video_path):
    result = run_command([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0", str(video_path),
    ])
    return "audio" in result.stdout.lower()


def get_music_files():
    if not MUSIC_DIR.exists():
        return []
    return [
        p for p in MUSIC_DIR.rglob("*")
        if p.is_file() and p.suffix.lower() in MUSIC_EXTENSIONS
    ]


def get_scene_images(scenes, story_output):
    images = []
    for scene in scenes:
        scene_id = scene.get("scene_id")
        if scene_id is None:
            raise ValueError("A scene is missing its scene_id.")
        if not scene.get("image_generated"):
            raise RuntimeError(f"Scene {scene_id} is not marked as image_generated.")

        image_path = story_output / f"scene_{int(scene_id):03d}.jpg"
        if not image_path.exists() or image_path.stat().st_size == 0:
            raise FileNotFoundError(f"Scene image is missing: {image_path}")
        images.append(image_path)

    if not images:
        raise RuntimeError("No scene images found.")
    return images


def get_scene_durations(scenes, timing_path, audio_duration):
    """Set each still-image duration from the first spoken word in each scene."""
    if not timing_path.exists():
        raise FileNotFoundError(f"Missing aligned timing file: {timing_path}")

    timings = load_json(timing_path)
    if not isinstance(timings, list) or not timings:
        raise ValueError("timing.json is empty or invalid.")

    if any(item.get("timing_source") != "edge_tts_word_boundary_v1" for item in timings if isinstance(item, dict)):
        raise ValueError(
            "timing.json contains old estimated timestamps. "
            "Run voice_generator.py --realign for this story before video generation."
        )

    scene_first_word = {}
    for item in timings:
        if not isinstance(item, dict):
            continue
        if item.get("scene_id") is None:
            continue
        try:
            start = float(item["start"])
        except (KeyError, TypeError, ValueError):
            continue
        key = str(item["scene_id"])
        scene_first_word[key] = min(start, scene_first_word.get(key, start))

    scene_starts = [0.0]
    for scene in scenes[1:]:
        scene_id = str(scene.get("scene_id"))
        if scene_id not in scene_first_word:
            raise ValueError(
                f"Scene {scene_id} has no aligned dialogue timestamps. "
                "Every rendered scene must contain at least one spoken dialogue."
            )
        scene_starts.append(scene_first_word[scene_id])

    if scenes:
        first_id = str(scenes[0].get("scene_id"))
        if first_id not in scene_first_word:
            raise ValueError(f"First scene {first_id} has no aligned dialogue timestamps.")

    # Use the first scene's actual first word as the anchor, but preserve any
    # initial silence from the beginning of the voiceover.
    scene_starts[0] = 0.0
    boundaries = scene_starts + [float(audio_duration)]

    durations = []
    for index in range(len(scenes)):
        duration = boundaries[index + 1] - boundaries[index]
        if duration <= 0.15:
            raise ValueError(
                f"Scene {scenes[index].get('scene_id')} has an invalid display duration: {duration:.3f}s."
            )
        durations.append(duration)

    # The durations must cover the voiceover exactly; no proportional rescaling.
    if abs(sum(durations) - audio_duration) > 0.05:
        raise RuntimeError("Scene durations do not add up to the voiceover duration.")
    return durations


def hex_to_rgba(hex_str, alpha=255):
    h = str(hex_str).strip().lstrip("#")
    if len(h) != 6:
        h = "FFFFFF"
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(alpha))


def resolve_font_path(caption_data):
    filename = caption_data.get("font", {}).get("filename", "")
    if filename and (FONTS_DIR / filename).is_file():
        return FONTS_DIR / filename
    ttf_files = sorted(FONTS_DIR.glob("*.ttf"))
    if ttf_files:
        return random.choice(ttf_files)
    raise FileNotFoundError(f"No TTF fonts found in {FONTS_DIR}")


def draw_cloud_pill(canvas, bbox, style):
    x0, y0, x1, y1 = bbox
    pad_x = 42
    pad_y = 22
    bx0, by0, bx1, by1 = int(x0 - pad_x), int(y0 - pad_y), int(x1 + pad_x), int(y1 + pad_y)

    pill_alpha = int(max(0.0, min(1.0, float(style.get("pill_opacity", 0.92)))) * 255)
    fill_rgba = hex_to_rgba(style.get("pill_fill", "#DFF3FF"), pill_alpha)
    border_rgba = hex_to_rgba(style.get("pill_border", "#C8B6FF"), pill_alpha)
    border_w = int(style.get("pill_border_width", 6))

    badge_layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(badge_layer)

    radius = max(24, (by1 - by0) // 2)
    bdraw.rounded_rectangle([bx0, by0, bx1, by1], radius=radius, fill=fill_rgba, outline=border_rgba, width=border_w)

    span_w = max(1, bx1 - bx0)
    bumps = max(4, min(9, span_w // 95))
    step = span_w / bumps
    bump_r = int(step * 0.58)
    for i in range(bumps):
        cx = int(bx0 + (i + 0.5) * step)
        bdraw.ellipse([cx - bump_r, by0 - bump_r // 2, cx + bump_r, by0 + bump_r], fill=fill_rgba, outline=border_rgba, width=border_w)
        bdraw.ellipse([cx - bump_r, by1 - bump_r, cx + bump_r, by1 + bump_r // 2], fill=fill_rgba, outline=border_rgba, width=border_w)

    bdraw.rounded_rectangle([bx0 + 4, by0 + 4, bx1 - 4, by1 - 4], radius=max(20, radius - 4), fill=fill_rgba)
    canvas.alpha_composite(badge_layer)


def apply_alpha(img, alpha_mult):
    alpha_mult = max(0.0, min(1.0, float(alpha_mult)))
    if alpha_mult >= 0.999:
        return img
    out = img.copy()
    r, g, b, a = out.split()
    a = a.point(lambda p: int(p * alpha_mult))
    return Image.merge("RGBA", (r, g, b, a))



def split_words_two_lines(words):
    if len(words) <= 3:
        return [words]
    mid = (len(words) + 1) // 2
    return [words[:mid], words[mid:]]


def compute_fitted_font_size(lines, font_path, base_size, width):
    max_line_w = width * 0.86
    size = int(base_size)
    min_size = 34

    while size > min_size:
        fnt = ImageFont.truetype(str(font_path), int(size * 1.12))
        space_w = fnt.getlength(" ")
        widest = 0.0
        for line in lines:
            line_w = sum(
                max(1.0, float(fnt.getbbox(str(w.get("text", "")).strip())[2] - fnt.getbbox(str(w.get("text", "")).strip())[0]))
                for w in line
            ) + space_w * max(0, len(line) - 1)
            widest = max(widest, line_w)
        if widest <= max_line_w:
            return size
        size = max(min_size, int(size * 0.92))

    return min_size


def render_word_card(word_entry, style, font_path, font_size, is_active):
    style_type = style.get("style_type", "karaoke_bounce")
    stroke_w = int(style.get("stroke_width", 8))
    sx, sy = style.get("shadow_offset", [0, 5])
    shadow_rgba = hex_to_rgba(style.get("shadow_color", "#1A1A2E"), 210)
    outline_rgba = hex_to_rgba(style.get("stroke_color", "#1A1A2E"), 255)

    txt = str(word_entry.get("text", "")).strip()
    scale_mult = 1.12 if (style_type == "karaoke_bounce" and is_active) else 1.0
    fnt = ImageFont.truetype(str(font_path), max(24, int(font_size * scale_mult)))

    ascent, descent = fnt.getmetrics()
    bbox = fnt.getbbox(txt)
    w_width = max(1.0, float(bbox[2] - bbox[0]))
    top_pad = max(float(ascent), float(-bbox[1])) + stroke_w + abs(sy) + 28
    bot_pad = max(float(descent), float(bbox[3])) + stroke_w + abs(sy) + 28
    side_pad = stroke_w + abs(sx) + 32

    img_w = max(40, int(math.ceil(w_width + side_pad * 2)))
    img_h = max(40, int(math.ceil(top_pad + bot_pad)))
    img = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    if style_type == "pastel_candy":
        fill_hex = word_entry.get("color", "#FFAFCC")
    elif style_type == "karaoke_bounce" and is_active:
        fill_hex = style.get("active_color", "#FF9F1C")
    else:
        fill_hex = style.get("text_color", "#FFFFFF")

    fill_rgba = hex_to_rgba(fill_hex, 255)
    draw_x = side_pad - bbox[0]
    baseline_y = top_pad

    draw.text(
        (draw_x + sx, baseline_y + sy),
        txt,
        font=fnt,
        fill=shadow_rgba,
        anchor="ls",
        stroke_width=stroke_w,
        stroke_fill=shadow_rgba,
    )
    draw.text(
        (draw_x, baseline_y),
        txt,
        font=fnt,
        fill=fill_rgba,
        anchor="ls",
        stroke_width=stroke_w,
        stroke_fill=outline_rgba,
    )

    return img, w_width, top_pad, bot_pad


def render_caption_overlay_video(caption_data, audio_duration, width, height, overlay_mov_path):
    """Stream 5-7 word multi-line fade-in + floating caption frames into a single overlay video."""
    style = caption_data.get("style", {})
    captions = caption_data.get("captions", [])
    font_path = resolve_font_path(caption_data)

    y_ratio = float(style.get("y_ratio", 0.78))
    fade_out = float(style.get("fade_out_sec", 0.16))
    word_fade_in = float(style.get("word_fade_in_sec", 0.13))
    float_px = float(style.get("float_px", 10))
    float_hz = float(style.get("float_hz", 1.2))
    style_type = style.get("style_type", "karaoke_bounce")
    raw_font_size = int(style.get("font_size", 80))

    phrase_blocks = []
    for cap in captions:
        c_start = float(cap["start"])
        c_end = float(cap["end"])
        if c_end <= c_start:
            continue

        words = cap.get("words", [])
        if not words:
            words = [{"text": cap.get("text", ""), "start": c_start, "end": c_end}]

        lines = split_words_two_lines(words)
        fitted_size = compute_fitted_font_size(lines, font_path, raw_font_size, width)
        measure_font = ImageFont.truetype(str(font_path), int(fitted_size * 1.12))
        space_w = measure_font.getlength(" ")
        ascent, descent = measure_font.getmetrics()
        line_height = max(float(ascent + descent), fitted_size * 1.25) + 14

        num_lines = len(lines)
        total_block_h = line_height * num_lines

        positioned_words = []
        min_left = float(width)
        max_right = 0.0

        for line_idx, line_words in enumerate(lines):
            line_widths = []
            for w in line_words:
                txt = str(w.get("text", "")).strip()
                bb = measure_font.getbbox(txt)
                line_widths.append(max(1.0, float(bb[2] - bb[0])))

            line_total_w = sum(line_widths) + space_w * max(0, len(line_words) - 1)
            line_left = (width - line_total_w) / 2.0
            min_left = min(min_left, line_left)
            max_right = max(max_right, line_left + line_total_w)

            rel_y = -total_block_h / 2.0 + (line_idx + 0.65) * line_height

            cur_x = line_left
            for w_in_line, ww in enumerate(line_widths):
                w = line_words[w_in_line]
                w_start = float(w.get("start", c_start))
                w_end = float(w.get("end", c_end))
                reveal_at = max(c_start, min(w_start, c_end - 0.05))
                positioned_words.append({
                    "entry": w,
                    "font_size": fitted_size,
                    "start": reveal_at,
                    "active_end": max(reveal_at + 0.05, w_end),
                    "center_x": cur_x + ww / 2.0,
                    "rel_y": rel_y,
                })
                cur_x += ww + space_w

        phrase_blocks.append({
            "start": c_start,
            "end": c_end,
            "left": min_left,
            "right": max_right,
            "top": -total_block_h / 2.0,
            "bottom": total_block_h / 2.0,
            "words": positioned_words,
        })

    card_cache = {}
    for block in phrase_blocks:
        for pw in block["words"]:
            for active_flag in (False, True):
                key = (id(pw["entry"]), pw["font_size"], active_flag)
                if key not in card_cache:
                    card_cache[key] = render_word_card(
                        pw["entry"], style, font_path, pw["font_size"], active_flag
                    )

    total_frames = max(1, math.ceil(audio_duration * FPS))
    base_y_center = int(height * y_ratio)

    ffmpeg_cmd = [
        "ffmpeg", "-y", "-hide_banner",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-s", f"{width}x{height}",
        "-pix_fmt", "rgba",
        "-r", str(FPS),
        "-i", "-",
        "-c:v", "qtrle",
        "-pix_fmt", "argb",
        str(overlay_mov_path),
    ]

    proc = subprocess.Popen(
        ffmpeg_cmd,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    try:
        for frame_idx in range(total_frames):
            t = frame_idx / FPS
            frame_img = Image.new("RGBA", (width, height), (0, 0, 0, 0))

            for block in phrase_blocks:
                if not (block["start"] <= t <= block["end"]):
                    continue

                bob_y = float_px * math.sin(2.0 * math.pi * float_hz * (t - block["start"]))
                phrase_center_y = base_y_center + bob_y

                rem = block["end"] - t
                phrase_alpha = (rem / fade_out) if (fade_out > 0 and rem < fade_out) else 1.0
                phrase_alpha = max(0.0, min(1.0, phrase_alpha))

                if style_type == "cloud_pill":
                    pill_bbox = (
                        block["left"],
                        phrase_center_y + block["top"],
                        block["right"],
                        phrase_center_y + block["bottom"],
                    )
                    temp_pill = Image.new("RGBA", (width, height), (0, 0, 0, 0))
                    draw_cloud_pill(temp_pill, pill_bbox, style)
                    frame_img.alpha_composite(apply_alpha(temp_pill, phrase_alpha))

                for pw in block["words"]:
                    if t < pw["start"]:
                        continue

                    w_elapsed = t - pw["start"]
                    w_alpha = (w_elapsed / word_fade_in) if (word_fade_in > 0 and w_elapsed < word_fade_in) else 1.0
                    w_alpha = max(0.0, min(1.0, w_alpha)) * phrase_alpha

                    is_active = (
                        style_type == "karaoke_bounce"
                        and pw["start"] <= t <= pw["active_end"]
                    )
                    card, _, _, _ = card_cache[(id(pw["entry"]), pw["font_size"], is_active)]

                    paste_x = int(pw["center_x"] - card.width / 2.0)
                    paste_y = int(phrase_center_y + pw["rel_y"] - card.height / 2.0)
                    frame_img.alpha_composite(apply_alpha(card, w_alpha), (paste_x, paste_y))

            proc.stdin.write(frame_img.tobytes())

        proc.stdin.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace")
        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"Overlay video encoding failed:\n{stderr_out[-3000:]}")
    except Exception:
        proc.kill()
        proc.wait()
        raise


def build_video(
    images,
    durations,
    audio_path,
    output_path,
    audio_duration,
    overlay_mov_path,
    width,
    height,
    music_path=None,
):
    count = len(images)
    if count != len(durations) or count == 0:
        raise ValueError("Invalid images or durations supplied to video generator.")

    command = ["ffmpeg", "-y", "-hide_banner"]

    for idx, (img_path, dur) in enumerate(zip(images, durations)):
        seg_dur = max(0.25, dur + (TRANSITION if idx < count - 1 else 0.0))
        command.extend([
            "-loop", "1",
            "-framerate", str(FPS),
            "-t", f"{seg_dur + 0.5:.3f}",
            "-i", str(img_path),
        ])

    audio_idx = count
    command.extend(["-i", str(audio_path)])

    music_idx = None
    if music_path:
        music_idx = count + 1
        command.extend(["-stream_loop", "-1", "-i", str(music_path)])

    overlay_idx = (count + 2) if music_path else (count + 1)
    command.extend(["-i", str(overlay_mov_path)])

    filters = []
    oversize_w = int(width * MAX_ZOOM)
    oversize_w += oversize_w % 2
    oversize_h = int(height * MAX_ZOOM)
    oversize_h += oversize_h % 2

    for idx, dur in enumerate(durations):
        seg_dur = max(0.25, dur + (TRANSITION if idx < count - 1 else 0.0))
        pan_x = f"(iw-{width})/2+(iw-{width})/4*sin(2*PI*t/{seg_dur:.3f})"
        pan_y = f"(ih-{height})/2+(ih-{height})/4*cos(2*PI*t/{seg_dur:.3f})"
        filters.append(
            f"[{idx}:v]"
            f"fps={FPS},"
            f"scale={oversize_w}:{oversize_h}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height}:{pan_x}:{pan_y},"
            f"trim=duration={seg_dur:.3f},"
            f"setsar=1,settb=AVTB,setpts=PTS-STARTPTS[v{idx}]"
        )

    if count == 1:
        cur_label = "[v0]"
    else:
        prev = "[v0]"
        elapsed = 0.0
        for idx in range(1, count):
            elapsed += durations[idx - 1]
            out_lbl = f"[x{idx}]"
            filters.append(
                f"{prev}[v{idx}]xfade=transition=fade:duration={TRANSITION}:offset={elapsed:.3f}{out_lbl}"
            )
            prev = out_lbl
        cur_label = prev

    filters.append(
        f"{cur_label}trim=duration={audio_duration:.3f},setpts=PTS-STARTPTS,fps={FPS},format=rgba[base_v]"
    )
    filters.append(
        f"[{overlay_idx}:v]fps={FPS},format=rgba[ov_v]"
    )
    filters.append(
        "[base_v][ov_v]overlay=0:0:shortest=1,format=yuv420p[vout]"
    )

    if music_path:
        filters.append(
            f"[{music_idx}:a]volume={MUSIC_VOLUME},atrim=duration={audio_duration:.3f},asetpts=PTS-STARTPTS[music]"
        )
        filters.append(
            f"[{audio_idx}:a]volume=1.0,aresample=44100,atrim=duration={audio_duration:.3f},asetpts=PTS-STARTPTS[voice]"
        )
        filters.append(
            "[voice][music]amix=inputs=2:duration=first:dropout_transition=2,"
            f"atrim=duration={audio_duration:.3f},asetpts=PTS-STARTPTS[aout]"
        )
    else:
        filters.append(
            f"[{audio_idx}:a]aresample=44100,atrim=duration={audio_duration:.3f},asetpts=PTS-STARTPTS[aout]"
        )

    command.extend([
        "-filter_complex", ";".join(filters),
        "-map", "[vout]",
        "-map", "[aout]",
        "-c:v", "libx264",
        "-preset", VIDEO_PRESET,
        "-crf", str(VIDEO_CRF),
        "-pix_fmt", "yuv420p",
        "-r", str(FPS),
        "-c:a", "aac",
        "-b:a", "192k",
        "-t", f"{audio_duration:.3f}",
        "-movflags", "+faststart",
        str(output_path),
    ])

    run_command(command)


def prepare_captions(data, video_id, story_output):
    caption_path = story_output / "captions.json"
    need_regen = not caption_path.exists()

    if not need_regen:
        existing = load_json(caption_path)
        existing_captions = existing.get("captions", [])

        if (
            existing.get("style_name") not in CAPTION_STYLES
            or not existing_captions
            or existing.get("timing_source") != "edge_tts_word_boundary_v1"
        ):
            need_regen = True
        else:
            need_regen = any(
                len(cap.get("words", [])) < 5
                for cap in existing_captions[:-1]
            )

    if need_regen:
        print("[CAPTIONS] Regenerating captions for word-by-word display (minimum 5 words per block)...")
        result = generate_caption_data(video_id, preferred_style=data.get("caption_style"))
        if not result:
            raise RuntimeError("Caption generator returned no data.")
        data["captions_generated"] = True
        save_json(DATA_DIR / f"{video_id}.json", data)

    caption_data = load_json(caption_path)
    if not caption_data.get("captions"):
        raise RuntimeError("captions.json contains no captions.")

    for index, cap in enumerate(caption_data["captions"][:-1], start=1):
        word_count = len(cap.get("words", []))
        if word_count < 5:
            raise RuntimeError(
                f"Caption block {index} has only {word_count} words. "
                "Update caption_generator.py so non-final blocks contain at least 5 words."
            )

    return caption_data


def process_story(json_path):
    data = load_json(json_path)
    width, height = get_video_dimensions(data)
    video_id = data.get("video_id", json_path.stem)
    title = data.get("title", video_id)

    if bool(data.get("video_generated")):
        print(f"[SKIP] {video_id}: Marked as video_generated in JSON.")
        return

    story_output = OUTPUT_DIR / video_id
    final_existing = story_output / "final_video.mp4"
    marker_existing = story_output / ".caption_overlay_version"
    if (
        bool(data.get("video_generated"))
        and final_existing.exists()
        and final_existing.stat().st_size > 0
        and marker_existing.is_file()
        and marker_existing.read_text(encoding="utf-8").strip() == OVERLAY_MARKER
    ):
        print(f"[SKIP] {video_id}: Video already uses the current audio-sync version.")
        return

    story_output = OUTPUT_DIR / video_id
    story_output.mkdir(parents=True, exist_ok=True)

    final_path = story_output / "final_video.mp4"
    temp_path = story_output / "final_video.tmp.mp4"
    overlay_mov_path = story_output / "captions_overlay.mov"
    audio_path = story_output / "voiceover.mp3"
    timing_path = story_output / "timing.json"
    marker_path = story_output / ".caption_overlay_version"

    if not data.get("slides_generated") or not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Slides or voiceover not ready.")
        return

    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FileNotFoundError(f"Voiceover missing or empty: {audio_path}")

    scenes = data.get("scenes", [])
    if not scenes:
        raise RuntimeError("No scenes found in story JSON.")

    images = get_scene_images(scenes, story_output)
    audio_duration = get_audio_duration(audio_path)
    caption_data = prepare_captions(data, video_id, story_output)
    durations = get_scene_durations(scenes, timing_path, audio_duration)

    print(f"\n[VIDEO] Processing: {title} ({width}x{height})")
    print(f"[CAPTIONS] Style: {caption_data.get('style_name')} | Font: {caption_data.get('font', {}).get('filename')}")

    render_caption_overlay_video(
        caption_data=caption_data,
        audio_duration=audio_duration,
        width=width,
        height=height,
        overlay_mov_path=overlay_mov_path,
    )

    music_files = get_music_files()
    music_path = random.choice(music_files) if music_files else None

    if temp_path.exists():
        temp_path.unlink()

    try:
        build_video(
            images=images,
            durations=durations,
            audio_path=audio_path,
            output_path=temp_path,
            audio_duration=audio_duration,
            overlay_mov_path=overlay_mov_path,
            width=width,
            height=height,
            music_path=music_path,
        )

        if not temp_path.exists() or temp_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create the video.")

        video_duration = get_video_duration(temp_path)
        if video_duration <= 0 or not has_audio_stream(temp_path):
            raise RuntimeError("Final video missing valid duration or audio.")

        temp_path.replace(final_path)
        marker_path.write_text(OVERLAY_MARKER, encoding="utf-8")
        data["captions_generated"] = True
        data["video_generated"] = True
        save_json(json_path, data)

        print(f"[SUCCESS] Video generated: {final_path} ({video_duration:.2f}s)")
    except Exception:
        data["video_generated"] = False
        save_json(json_path, data)
        if temp_path.exists():
            temp_path.unlink()
        raise


def main(filename=None):
    json_files = [DATA_DIR / filename] if filename else sorted(DATA_DIR.glob("*.json"))
    pending = []

    for json_path in json_files:
        if not json_path.exists():
            continue
        try:
            data = load_json(json_path)
            video_id = data.get("video_id", json_path.stem)

            final_path = OUTPUT_DIR / video_id / "final_video.mp4"
            marker_path = OUTPUT_DIR / video_id / ".caption_overlay_version"
            is_current = (
                bool(data.get("video_generated"))
                and final_path.exists()
                and final_path.stat().st_size > 0
                and marker_path.is_file()
                and marker_path.read_text(encoding="utf-8").strip() == OVERLAY_MARKER
            )
            if is_current:
                continue

            if data.get("slides_generated") and data.get("voiceover_generated"):
                pending.append(json_path)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    selected = pending[:MAX_VIDEOS_PER_RUN]
    if not selected:
        print("[INFO] No pending videos ready for generation.")
        return

    for json_path in selected:
        try:
            process_story(json_path)
        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")


if __name__ == "__main__":
    filename = sys.argv[1] if len(sys.argv) > 1 else None
    main(filename)
