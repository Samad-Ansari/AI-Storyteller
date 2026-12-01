
import json
import math
import random
import re
import subprocess
import sys

from pathlib import Path

from caption_generator import generate_caption_data


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
MUSIC_DIR = BASE_DIR / "assets" / "music"
FONTS_DIR = BASE_DIR / "fonts"

WIDTH = 1920
HEIGHT = 1080
FPS = 30

TRANSITION = 0.6
MUSIC_VOLUME = 0.10

VIDEO_CRF = 20
VIDEO_PRESET = "medium"

MAX_VIDEOS_PER_RUN = 1

CAPTION_VERSION = "landscape-bottom-v2"

MUSIC_EXTENSIONS = {
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"
}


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
        text=True
    )

    if result.returncode != 0:
        raise RuntimeError(result.stderr[-5000:])

    return result


def get_audio_duration(audio_path):
    result = run_command([
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(audio_path)
    ])

    try:
        duration = float(result.stdout.strip())

    except (ValueError, TypeError):
        result = run_command([
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(audio_path)
        ])

        duration = float(result.stdout.strip())

    if duration <= 0:
        raise RuntimeError("Voiceover has an invalid duration.")

    return duration


def get_video_duration(video_path):
    result = run_command([
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(video_path)
    ])

    return float(result.stdout.strip())


def has_audio_stream(video_path):
    result = run_command([
        "ffprobe",
        "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=codec_type",
        "-of", "csv=p=0",
        str(video_path)
    ])

    return "audio" in result.stdout.lower()


def get_music_files():
    if not MUSIC_DIR.exists():
        return []

    return [
        path for path in MUSIC_DIR.rglob("*")
        if path.is_file()
        and path.suffix.lower() in MUSIC_EXTENSIONS
    ]


def get_scene_images(scenes, story_output):
    images = []

    for scene in scenes:
        scene_id = scene.get("scene_id")

        if scene_id is None:
            raise ValueError("A scene is missing its scene_id.")

        scene_number = int(scene_id)

        # Support both existing two-digit and three-digit filenames.
        possible_paths = [
            story_output / f"scene_{scene_number:02d}.jpg",
            story_output / f"scene_{scene_number:03d}.jpg"
        ]

        image_path = next(
            (path for path in possible_paths if path.exists()),
            None
        )

        if not scene.get("image_generated"):
            raise RuntimeError(
                f"Scene {scene_id} is not marked as image_generated."
            )

        if (
            image_path is None
            or image_path.stat().st_size == 0
        ):
            raise FileNotFoundError(
                f"Scene image is missing: {possible_paths[0]}"
            )

        images.append(image_path)

    if not images:
        raise RuntimeError("No scene images found.")

    return images


def get_scene_durations(scenes, timing_path, audio_duration):
    if not timing_path.is_file():
        raise FileNotFoundError(
            f"Missing timing file: {timing_path}. Run voice_generator.py first."
        )

    timings = load_json(timing_path)

    if not isinstance(timings, list) or not timings:
        raise ValueError("timing.json is empty or invalid.")

    def normalize_scene_id(value):
        try:
            return str(int(value))
        except (TypeError, ValueError):
            return str(value)

    # Find the first word timestamp for every scene.
    scene_starts = {}

    for item in timings:
        try:
            scene_id = normalize_scene_id(item["scene_id"])
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if 0 <= start < end <= audio_duration + 0.1:
            scene_starts[scene_id] = min(
                scene_starts.get(scene_id, start),
                start
            )

    scene_ids = [
        normalize_scene_id(scene.get("scene_id", scene.get("scene_number", index)))
        for index, scene in enumerate(scenes, start=1)
    ]

    missing = [sid for sid in scene_ids if sid not in scene_starts]

    if missing:
        raise ValueError(
            f"Missing timing data for scenes: {', '.join(missing)}"
        )

    starts = [scene_starts[sid] for sid in scene_ids]

    # The first scene starts at the beginning of the voiceover.
    if any(starts[i] <= starts[i - 1] for i in range(1, len(starts))):
        raise ValueError("Scene timings are not in story order.")

    # Do not append the first scene's timestamp again.
    boundaries = [0.0] + starts[1:] + [audio_duration]

    durations = [
        boundaries[i + 1] - boundaries[i]
        for i in range(len(scenes))
    ]

    if any(duration <= 0 for duration in durations):
        raise ValueError(f"Invalid scene durations: {durations}")

    return durations


def ass_time(seconds):
    seconds = max(0, float(seconds))

    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    remaining = seconds % 60

    return (
        f"{hours}:"
        f"{minutes:02d}:"
        f"{remaining:05.2f}"
    )


def ass_color(hex_color, opacity=1.0):
    color = str(hex_color).strip().lstrip("#")

    if len(color) != 6:
        color = "FFFFFF"

    red = int(color[0:2], 16)
    green = int(color[2:4], 16)
    blue = int(color[4:6], 16)

    alpha = round((1 - max(0, min(1, opacity))) * 255)

    return f"&H{alpha:02X}{blue:02X}{green:02X}{red:02X}"


def escape_ass_text(text):
    text = str(text)

    return (
        text.replace("\\", "\\\\")
        .replace("{", "\\{")
        .replace("}", "\\}")
        .replace("\n", " ")
    )


def escape_filter_path(path):
    path = str(Path(path).resolve()).replace("\\", "/")

    path = path.replace(":", r"\:")
    path = path.replace("'", r"\'")
    path = path.replace(",", r"\,")

    return path


def generate_ass_file(caption_data, ass_path):
    style = caption_data.get("style", {})
    captions = caption_data.get("captions", [])

    if not captions:
        raise ValueError("No captions found.")

    font_info = caption_data.get("font", {})
    filename = font_info.get("filename", "")

    font_path = FONTS_DIR / filename

    if not font_path.exists():
        raise FileNotFoundError(
            f"Caption font missing: {font_path}"
        )

    font_name = font_path.stem

    font_size = min(int(style.get("font_size", 60)), 68)
    bold = -1 if style.get("bold", True) else 0
    italic = -1 if style.get("italic", False) else 0

    white = ass_color("#FFFFFF")
    yellow = ass_color("#FFD21F")
    outline = ass_color("#000000")

    script = [
        "[Script Info]",
        "Title: AI Story Captions",
        f"; AIStoryCaptionFormat: {CAPTION_VERSION}",
        "ScriptType: v4.00+",
        f"PlayResX: {WIDTH}",
        f"PlayResY: {HEIGHT}",
        "WrapStyle: 2",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, "
        "SecondaryColour, OutlineColour, BackColour, Bold, Italic, "
        "Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, "
        "BorderStyle, Outline, Shadow, Alignment, MarginL, "
        "MarginR, MarginV, Encoding",
        (
            f"Style: Caption,{font_name},{font_size},"
            f"{white},{white},{outline},&H66000000,"
            f"{bold},{italic},0,0,100,100,0,0,"
            f"3,14,0,2,120,120,120,1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, "
        "MarginR, MarginV, Effect, Text"
    ]

    for caption in captions:
        words = caption.get("words", [])

        if not words:
            continue

        try:
            caption_end = float(caption["end"])
        except (KeyError, TypeError, ValueError):
            continue

        clean_words = []

        for word in words:
            try:
                start = float(word["start"])
                end = float(word["end"])
                text = str(word.get("text", "")).strip().upper()

            except (KeyError, TypeError, ValueError):
                continue

            if text and end > start:
                clean_words.append({
                    "text": text,
                    "start": start,
                    "end": end
                })

        if not clean_words:
            continue

        # Keep short phrases on one line.
        plain_phrase = " ".join(
            escape_ass_text(word["text"])
            for word in clean_words
        )

        # Show the complete phrase and highlight one word at a time.
        for active_index, active_word in enumerate(clean_words):
            start = active_word["start"]

            if active_index + 1 < len(clean_words):
                end = clean_words[active_index + 1]["start"]
            else:
                end = caption_end

            end = min(end, caption_end)

            if end <= start:
                continue

            highlighted_parts = []

            for word_index, word in enumerate(clean_words):
                color = (
                    yellow
                    if word_index == active_index
                    else white
                )

                highlighted_parts.append(
                    f"{{\\c{color}}}"
                    f"{escape_ass_text(word['text'])}"
                    f"{{\\c{white}}}"
                )

            highlighted_text = " ".join(highlighted_parts)

            script.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(end)},"
                f"Caption,,120,120,120,,{highlighted_text}"
            )

    ass_path.parent.mkdir(parents=True, exist_ok=True)

    with open(ass_path, "w", encoding="utf-8-sig") as f:
        f.write("\n".join(script) + "\n")

    return ass_path


def has_current_caption_format(ass_path):
    if not ass_path.is_file():
        return False

    with open(ass_path, "r", encoding="utf-8-sig") as f:
        return (
            f"; AIStoryCaptionFormat: {CAPTION_VERSION}"
            in f.read()
        )


def build_video(
    images,
    durations,
    audio_path,
    output_path,
    audio_duration,
    ass_path,
    music_path=None
):
    count = len(images)

    if count != len(durations):
        raise ValueError("Image and duration counts do not match.")

    if count == 0:
        raise ValueError("No images supplied to video generator.")

    command = ["ffmpeg", "-y", "-hide_banner"]

    # Add scene image inputs.
    for index, (image_path, duration) in enumerate(
        zip(images, durations)
    ):
        segment_duration = duration

        if index < count - 1:
            segment_duration += TRANSITION

        command.extend([
            "-loop", "1",
            "-framerate", str(FPS),
            "-t", f"{segment_duration + 0.5:.3f}",
            "-i", str(image_path)
        ])

    # Narration input.
    audio_index = count

    command.extend([
        "-i", str(audio_path)
    ])

    # Optional looping background music.
    music_index = None

    if music_path:
        music_index = count + 1

        command.extend([
            "-stream_loop", "-1",
            "-i", str(music_path)
        ])

    filters = []

    # Prepare every scene in landscape format.
    for index, duration in enumerate(durations):
        segment_duration = duration

        if index < count - 1:
            segment_duration += TRANSITION

        frames = max(1, math.ceil(segment_duration * FPS))

        filters.append(
            f"[{index}:v]"
            f"scale={WIDTH}:{HEIGHT}:"
            f"force_original_aspect_ratio=increase,"
            f"crop={WIDTH}:{HEIGHT},"
            f"zoompan="
            f"z='min(zoom+0.00035,1.10)':"
            f"x='iw/2-(iw/zoom/2)':"
            f"y='ih/2-(ih/zoom/2)':"
            f"d={frames}:"
            f"s={WIDTH}x{HEIGHT}:"
            f"fps={FPS},"
            f"setsar=1,"
            f"settb=AVTB,"
            f"setpts=PTS-STARTPTS"
            f"[v{index}]"
        )

    # Crossfade between scenes.
    if count == 1:
        video_label = "[v0]"

    else:
        previous_label = "[v0]"
        elapsed = 0.0

        for index in range(1, count):
            output_label = f"[x{index}]"

            elapsed += durations[index - 1]

            filters.append(
                f"{previous_label}[v{index}]"
                f"xfade=transition=fade:"
                f"duration={TRANSITION}:"
                f"offset={elapsed:.3f}"
                f"{output_label}"
            )

            previous_label = output_label

        video_label = previous_label

    # Burn captions into the video.
    ass_filter_path = escape_filter_path(ass_path)
    font_directory = escape_filter_path(FONTS_DIR)

    filters.append(
        f"{video_label}"
        f"subtitles=filename='{ass_filter_path}':"
        f"fontsdir='{font_directory}',"
        f"trim=duration={audio_duration:.3f},"
        f"setpts=PTS-STARTPTS,"
        f"fps={FPS},"
        f"format=yuv420p"
        f"[vout]"
    )

    # Narration and background music.
    if music_path:
        filters.append(
            f"[{music_index}:a]"
            f"volume={MUSIC_VOLUME},"
            f"atrim=duration={audio_duration:.3f},"
            f"asetpts=PTS-STARTPTS[music]"
        )

        filters.append(
            f"[{audio_index}:a]"
            f"volume=1.0,"
            f"aresample=44100,"
            f"asetpts=PTS-STARTPTS[voice]"
        )

        filters.append(
            "[voice][music]"
            "amix=inputs=2:duration=first:"
            "dropout_transition=2,"
            f"atrim=duration={audio_duration:.3f},"
            "asetpts=PTS-STARTPTS[aout]"
        )

    else:
        filters.append(
            f"[{audio_index}:a]"
            f"aresample=44100,"
            f"atrim=duration={audio_duration:.3f},"
            f"asetpts=PTS-STARTPTS[aout]"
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
        str(output_path)
    ])

    run_command(command)


def prepare_captions(data, video_id, story_output):
    caption_path = story_output / "captions.json"

    regenerate = True

    if caption_path.exists():
        try:
            existing = load_json(caption_path)

            if (
                existing.get("format_version") == "landscape-v2"
                and existing.get("captions")
            ):
                regenerate = False

        except Exception:
            regenerate = True

    if regenerate:
        print("[CAPTIONS] Generating landscape caption data...")

        result = generate_caption_data(video_id)

        if not result:
            raise RuntimeError("Caption generator returned no data.")

        data["captions_generated"] = True
        save_json(DATA_DIR / f"{video_id}.json", data)

    caption_data = load_json(caption_path)

    if not caption_data.get("captions"):
        raise RuntimeError("captions.json contains no captions.")

    return caption_data


def process_story(json_path):
    data = load_json(json_path)

    video_id = data.get("video_id", json_path.stem)
    title = data.get("title", video_id)

    story_output = OUTPUT_DIR / video_id
    story_output.mkdir(parents=True, exist_ok=True)

    final_path = story_output / "final_video.mp4"
    temp_path = story_output / "final_video.tmp.mp4"

    audio_path = story_output / "voiceover.mp3"
    timing_path = story_output / "timing.json"
    ass_path = story_output / "captions.ass"

    if data.get("video_generated") and final_path.exists():
        if has_current_caption_format(ass_path):
            print(f"[SKIP] {video_id}: Video already generated.")
            return

        print(
            f"[WARNING] {video_id}: Re-rendering video "
            "to update the landscape format."
        )

    if data.get("video_generated") and not final_path.exists():
        print(
            f"[WARNING] {video_id}: Video flag is true "
            "but file is missing."
        )

        data["video_generated"] = False
        save_json(json_path, data)

    if not data.get("slides_generated"):
        print(f"[SKIP] {video_id}: Slides are not generated.")
        return

    if not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Voiceover is not generated.")
        return

    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FileNotFoundError(
            f"Voiceover is missing or empty: {audio_path}"
        )

    scenes = data.get("scenes", [])

    if not scenes:
        raise RuntimeError("No scenes found in story JSON.")

    images = get_scene_images(scenes, story_output)

    print(f"\n[VIDEO] Processing: {title}")
    print(f"[ID] {video_id}")

    audio_duration = get_audio_duration(audio_path)

    print(f"[VOICE] Duration: {audio_duration:.2f}s")

    durations = get_scene_durations(
        scenes,
        timing_path,
        audio_duration
    )

    caption_data = prepare_captions(
        data,
        video_id,
        story_output
    )

    generate_ass_file(caption_data, ass_path)

    print(f"[CAPTIONS] Style: {caption_data.get('style_name', 'custom')}")
    print(f"[CAPTIONS] Font: {caption_data.get('font', {}).get('filename', 'Arial')}")
    print(f"[CAPTIONS] Count: {len(caption_data['captions'])}")

    music_files = get_music_files()
    music_path = random.choice(music_files) if music_files else None

    if music_path:
        print(f"[MUSIC] Selected: {music_path.relative_to(BASE_DIR)}")
    else:
        print("[MUSIC] No music found. Using narration only.")

    data["video_generated"] = False
    save_json(json_path, data)

    if temp_path.exists():
        temp_path.unlink()

    try:
        build_video(
            images=images,
            durations=durations,
            audio_path=audio_path,
            output_path=temp_path,
            audio_duration=audio_duration,
            ass_path=ass_path,
            music_path=music_path
        )

        if not temp_path.exists() or temp_path.stat().st_size == 0:
            raise RuntimeError("FFmpeg did not create the video.")

        video_duration = get_video_duration(temp_path)

        if video_duration <= 0:
            raise RuntimeError("Final video has invalid duration.")

        if not has_audio_stream(temp_path):
            raise RuntimeError("Final video has no audio stream.")

        if abs(video_duration - audio_duration) > 1.0:
            raise RuntimeError(
                f"Video duration ({video_duration:.2f}s) "
                f"does not match voiceover ({audio_duration:.2f}s)."
            )

        temp_path.replace(final_path)

        data["captions_generated"] = True
        data["video_generated"] = True

        save_json(json_path, data)

        print(f"[SUCCESS] Video generated: {final_path}")
        print(f"[INFO] Video duration: {video_duration:.2f}s")
        print("[INFO] Landscape video verified.")
        print("[INFO] Narration audio verified.")
        print("[INFO] Bottom captions rendered.")

    except Exception:
        data["video_generated"] = False
        save_json(json_path, data)

        if temp_path.exists():
            temp_path.unlink()

        raise


def main(filename=None):
    if filename:
        json_files = [DATA_DIR / filename]
    else:
        json_files = sorted(DATA_DIR.glob("*.json"))

    if not json_files:
        print("[INFO] No JSON files found.")
        return

    pending_files = []

    for json_path in json_files:
        if not json_path.exists():
            print(f"[ERROR] JSON file not found: {json_path}")
            continue

        try:
            data = load_json(json_path)

            video_id = data.get("video_id", json_path.stem)

            if data.get("video_generated"):
                final_path = OUTPUT_DIR / video_id / "final_video.mp4"

                if final_path.exists() and final_path.stat().st_size > 0:
                    ass_path = OUTPUT_DIR / video_id / "captions.ass"

                    if has_current_caption_format(ass_path):
                        continue

            if not data.get("slides_generated"):
                continue

            if not data.get("voiceover_generated"):
                continue

            pending_files.append(json_path)

        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    selected_files = pending_files[:MAX_VIDEOS_PER_RUN]

    if not selected_files:
        print("[INFO] No pending videos ready for generation.")
        return

    print(
        f"Processing {len(selected_files)} videos "
        f"(maximum {MAX_VIDEOS_PER_RUN} per run)."
    )

    for json_path in selected_files:
        try:
            process_story(json_path)

        except Exception as e:
            print(f"[ERROR] {json_path.name}: {e}")

    print("\nVideo generation process completed.")



if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Generate videos for pending stories."
    )

    parser.add_argument(
        "--input",
        dest="input_file",
        help="Optional story JSON filename or path."
    )

    parser.add_argument(
        "filename",
        nargs="?",
        help="Optional positional story JSON filename."
    )

    args = parser.parse_args()

    filename = args.input_file or args.filename

    if filename:
        candidate = Path(filename)

        if not candidate.is_absolute():
            if (BASE_DIR / candidate).is_file():
                candidate = BASE_DIR / candidate
            else:
                candidate = DATA_DIR / candidate

        main(str(candidate.relative_to(DATA_DIR)))
    else:
        main()
