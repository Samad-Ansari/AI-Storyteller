import json
import random
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
FONTS_DIR = BASE_DIR / "fonts"

MIN_WORDS_PER_CAPTION = 5
MAX_WORDS_PER_CAPTION = 7
MAX_CAPTION_DURATION = 4.6
MAX_STORIES_PER_RUN = 1
TIMING_VERSION = "edge_tts_word_boundary_v1"

CAPTION_STYLES = {
    "cloud_pill": {
        "style_type": "cloud_pill",
        "font_size": 74,
        "text_color": "#FFFFFF",
        "stroke_color": "#5C4D7D",
        "stroke_width": 5,
        "shadow_color": "#3D345B",
        "shadow_offset": [0, 5],
        "pill_fill": "#DFF3FF",
        "pill_border": "#C8B6FF",
        "pill_border_width": 6,
        "pill_opacity": 0.92,
        "y_ratio": 0.78,
        "fade_in_sec": 0.25,
        "fade_out_sec": 0.16,
        "float_px": 10,
        "float_hz": 1.1,
    },
    "pastel_candy": {
        "style_type": "pastel_candy",
        "font_size": 80,
        "word_colors": ["#FFAFCC", "#B7E4C7", "#A2D2FF", "#FDE4CF"],
        "stroke_color": "#FFFFFF",
        "stroke_width": 11,
        "shadow_color": "#3D2645",
        "shadow_offset": [0, 6],
        "y_ratio": 0.78,
        "fade_in_sec": 0.22,
        "fade_out_sec": 0.15,
        "float_px": 11,
        "float_hz": 1.3,
    },
    "karaoke_bounce": {
        "style_type": "karaoke_bounce",
        "font_size": 80,
        "text_color": "#FFFFFF",
        "active_color": "#FF9F1C",
        "stroke_color": "#1B4332",
        "stroke_width": 10,
        "shadow_color": "#081C15",
        "shadow_offset": [0, 6],
        "y_ratio": 0.78,
        "fade_in_sec": 0.20,
        "fade_out_sec": 0.15,
        "float_px": 10,
        "float_hz": 1.4,
    },
}


def load_json(path):
    with open(path, "r", encoding="utf-8") as file:
        return json.load(file)


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".tmp")
    with open(temp_path, "w", encoding="utf-8") as file:
        json.dump(data, file, indent=2, ensure_ascii=False)
    temp_path.replace(path)


def clean_word(word):
    return re.sub(r"\s+", " ", str(word)).strip()


def format_kids_text(text):
    cleaned = clean_word(text)
    return " ".join(
        part.upper() if part.isupper() and len(part) > 1 else part.capitalize()
        for part in cleaned.split(" ") if part
    )


def select_font():
    available = sorted(FONTS_DIR.glob("*.ttf"))
    if not available:
        raise FileNotFoundError(f"No TTF fonts found in {FONTS_DIR}")
    return random.choice(available)


def select_style(preferred=None):
    name = preferred if preferred in CAPTION_STYLES else random.choice(list(CAPTION_STYLES))
    return name, json.loads(json.dumps(CAPTION_STYLES[name]))


def load_word_timings(path):
    timings = load_json(path)
    if not isinstance(timings, list):
        raise ValueError("timing.json must contain a list.")

    words = []
    for item in timings:
        if not isinstance(item, dict):
            continue
        word = clean_word(item.get("text", item.get("word", "")))
        try:
            start = float(item["start"])
            end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if word and start >= 0 and end > start:
            words.append({"text": word, "start": start, "end": end})

    words.sort(key=lambda item: item["start"])
    if not words:
        raise ValueError("No valid word timings found.")

    # Do not silently accept the old duration-weighted timing file.
    source_items = [item for item in timings if isinstance(item, dict)]
    if not source_items or any(item.get("timing_source") != TIMING_VERSION for item in source_items):
        raise ValueError(
            "timing.json does not contain Edge TTS word-boundary timings. "
            "Run voice_generator.py --realign for this story first."
        )

    return words


def create_caption(words, style, word_offset=0):
    word_colors = style.get("word_colors", [])
    is_candy = style.get("style_type") == "pastel_candy" and bool(word_colors)
    formatted_words = []

    for index, item in enumerate(words):
        entry = {
            "text": format_kids_text(item["text"]),
            "start": round(item["start"], 3),
            "end": round(item["end"], 3),
        }
        if is_candy:
            entry["color"] = word_colors[(word_offset + index) % len(word_colors)]
        formatted_words.append(entry)

    return {
        "start": round(words[0]["start"], 3),
        "end": round(words[-1]["end"], 3),
        "text": " ".join(word["text"] for word in formatted_words),
        "words": formatted_words,
    }


def build_captions(words, style):
    captions = []
    current = []
    offset = 0

    for index, item in enumerate(words):
        current.append(item)
        next_word = words[index + 1] if index + 1 < len(words) else None
        duration = current[-1]["end"] - current[0]["start"]
        has_min_words = len(current) >= MIN_WORDS_PER_CAPTION
        sentence_end = has_min_words and current[-1]["text"].endswith((".", "?", "!", ";", ":"))
        word_limit = len(current) >= MAX_WORDS_PER_CAPTION
        duration_limit = has_min_words and (
            duration >= MAX_CAPTION_DURATION
            or (
                next_word is not None
                and next_word["end"] - current[0]["start"] > MAX_CAPTION_DURATION
            )
        )

        if sentence_end or word_limit or duration_limit or next_word is None:
            captions.append(create_caption(current, style, offset))
            offset += len(current)
            current = []

    return captions


def generate_caption_data(video_id, preferred_style=None):
    story_dir = OUTPUT_DIR / video_id
    timing_path = story_dir / "timing.json"
    caption_path = story_dir / "captions.json"

    if not timing_path.exists():
        raise FileNotFoundError(f"Missing timing file: {timing_path}")

    words = load_word_timings(timing_path)
    font_path = select_font()
    style_name, style = select_style(preferred_style)
    captions = build_captions(words, style)
    if not captions:
        raise ValueError("No captions generated.")

    result = {
        "video_id": video_id,
        "timing_source": TIMING_VERSION,
        "style_name": style_name,
        "font": {"filename": font_path.name, "path": str(font_path.resolve())},
        "style": style,
        "caption_count": len(captions),
        "captions": captions,
    }
    save_json(caption_path, result)
    return result


def process_story(json_path):
    data = load_json(json_path)
    video_id = data.get("video_id", json_path.stem)
    if not data.get("voiceover_generated"):
        print(f"[SKIP] {video_id}: Voiceover not generated.")
        return

    try:
        result = generate_caption_data(video_id, preferred_style=data.get("caption_style"))
        data["captions_generated"] = True
        save_json(json_path, data)
        print(f"[SUCCESS] {video_id}")
        print(f"[STYLE] {result['style_name']}")
        print(f"[FONT] {result['font']['filename']}")
        print(f"[CAPTIONS] {result['caption_count']}")
    except Exception as error:
        data["captions_generated"] = False
        save_json(json_path, data)
        print(f"[ERROR] {json_path.name}: {error}")
        raise


def main(filename=None):
    json_files = [DATA_DIR / filename] if filename else sorted(DATA_DIR.glob("*.json"))
    pending = []

    for path in json_files:
        if not path.exists():
            print(f"[ERROR] Missing JSON: {path}")
            continue
        try:
            data = load_json(path)
            if not data.get("voiceover_generated"):
                continue
            video_id = data.get("video_id", path.stem)
            caption_path = OUTPUT_DIR / video_id / "captions.json"
            if caption_path.exists():
                cap = load_json(caption_path)
                if (
                    data.get("captions_generated")
                    and cap.get("timing_source") == TIMING_VERSION
                    and cap.get("style_name") in CAPTION_STYLES
                ):
                    continue
            pending.append(path)
        except Exception as error:
            print(f"[ERROR] {path.name}: {error}")

    selected = pending[:MAX_STORIES_PER_RUN]
    if not selected:
        print("[INFO] No stories waiting for captions.")
        return

    print(f"Processing {len(selected)} stories (maximum {MAX_STORIES_PER_RUN}).")
    for path in selected:
        process_story(path)
    print("\nCaption generation completed.")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else None)
