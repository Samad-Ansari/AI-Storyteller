import argparse
import asyncio
import json
import re
import sys
from pathlib import Path
from typing import Any

try:
    import edge_tts
    from pydub import AudioSegment
except ImportError as exc:
    print(f"Missing dependencies. Run: pip install -r requirements.txt\n{exc}")
    raise SystemExit(1)


BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"
WORD_PATTERN = re.compile(r"\b[\w’'-]+\b", re.UNICODE)


def safe_name(value: Any, fallback: str) -> str:
    value = str(value if value is not None else fallback)
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._") or fallback


def load_story(json_path: Path) -> dict:
    with json_path.open("r", encoding="utf-8") as file:
        story = json.load(file)

    for field in ("video_id", "voice_profiles", "scenes"):
        if field not in story:
            raise ValueError(f"Missing JSON field: {field}")

    return story


def save_story(json_path: Path, story: dict) -> None:
    temp_path = json_path.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(story, file, indent=2, ensure_ascii=False)
    temp_path.replace(json_path)


def save_timing(path: Path, timings: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(".tmp")
    with temp_path.open("w", encoding="utf-8") as file:
        json.dump(timings, file, indent=2, ensure_ascii=False)
    temp_path.replace(path)


async def generate_dialogue_audio(
    text: str,
    profile: dict,
    output_path: Path,
    overwrite: bool,
    retries: int,
) -> bool:
    if output_path.exists() and output_path.stat().st_size > 0 and not overwrite:
        print(f"  [REUSE] {output_path.name}")
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, retries + 1):
        try:
            communicate = edge_tts.Communicate(
                text=text,
                voice=profile["voice"],
                rate=profile.get("rate", "+0%"),
                pitch=profile.get("pitch", "+0Hz"),
            )
            await communicate.save(str(output_path))

            if not output_path.exists() or output_path.stat().st_size == 0:
                raise RuntimeError("Audio file was not created.")

            print(f"  [OK] {output_path.name}")
            return True

        except Exception as error:
            print(f"  [WARN] Attempt {attempt}/{retries}: {error}")
            if attempt == retries:
                raise
            await asyncio.sleep(attempt * 2)

    return False


def audio_duration_ms(audio_path: Path) -> int:
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise FileNotFoundError(f"Missing or empty audio: {audio_path}")
    return len(AudioSegment.from_file(audio_path))


def combine_audio_files(
    input_files: list[Path],
    output_file: Path,
    pause_ms: int,
) -> None:
    if not input_files:
        raise ValueError(f"No audio files found for {output_file.name}")

    combined = AudioSegment.empty()
    silence = AudioSegment.silent(duration=max(0, pause_ms))

    for index, input_file in enumerate(input_files):
        combined += AudioSegment.from_file(input_file, format="mp3")
        if index < len(input_files) - 1:
            combined += silence

    output_file.parent.mkdir(parents=True, exist_ok=True)
    combined.export(output_file, format="mp3", bitrate="192k")
    print(f"[OK] Created {output_file.name}")


def add_dialogue_word_timings(
    timings: list[dict],
    dialogue_text: str,
    dialogue_duration_ms: int,
    offset_ms: int,
    scene_id: int,
    dialogue_id: str,
) -> None:
    words = WORD_PATTERN.findall(str(dialogue_text or ""))
    if not words:
        return

    weights = [max(1, len(word)) for word in words]
    total_weight = sum(weights)
    cursor = 0.0

    for word, weight in zip(words, weights):
        start_ms = offset_ms + cursor
        cursor += dialogue_duration_ms * weight / total_weight
        end_ms = offset_ms + cursor

        timings.append({
            "text": word,
            "start": round(start_ms / 1000, 3),
            "end": round(end_ms / 1000, 3),
            "scene_id": scene_id,
            "dialogue_id": dialogue_id,
        })


async def run(args: argparse.Namespace) -> None:
    json_path = Path(args.input)
    if not json_path.is_absolute():
        json_path = BASE_DIR / json_path

    if not json_path.is_file():
        raise FileNotFoundError(f"Story JSON not found: {json_path}")

    story = load_story(json_path)

    if story.get("voiceover_generated", False) and not args.overwrite:
        print(f"[SKIP] Voiceover already generated: {story.get('title', json_path.stem)}")
        return

    voice_profiles: dict[str, dict] = story.get("voice_profiles", {})
    default_profile_id = next(iter(voice_profiles), None)
    if not default_profile_id:
        raise ValueError("No voice profiles defined in story JSON.")

    video_slug = safe_name(story.get("video_id"), json_path.stem)
    story_out_dir = OUTPUT_DIR / video_slug / "audio"
    dialogues_dir = story_out_dir / "dialogues"
    scenes_dir = story_out_dir / "scenes"
    output_dir = OUTPUT_DIR / video_slug 

    timings: list[dict] = []
    scene_audio_files: list[Path] = []
    cursor_ms = 0

    for scene in story.get("scenes", []):
        scene_id = scene.get("scene_id", 0)
        scene_tag = f"scene_{int(scene_id):03d}" if str(scene_id).isdigit() else safe_name(scene_id, "scene")
        dialogue_files: list[Path] = []

        for idx, dialogue in enumerate(scene.get("dialogues", []), start=1):
            text = str(dialogue.get("text", "")).strip()
            if not text:
                continue

            profile_id = dialogue.get("voice_profile_id") or default_profile_id
            profile = voice_profiles.get(profile_id)
            if not profile:
                raise KeyError(f"Voice profile '{profile_id}' not found in voice_profiles.")

            dialogue_id = safe_name(dialogue.get("dialogue_id"), f"dialogue_{idx:03d}")
            dialogue_path = dialogues_dir / f"{scene_tag}_{dialogue_id}.mp3"

            await generate_dialogue_audio(
                text=text,
                profile=profile,
                output_path=dialogue_path,
                overwrite=args.overwrite,
                retries=args.retries,
            )

            duration_ms = audio_duration_ms(dialogue_path)
            add_dialogue_word_timings(
                timings=timings,
                dialogue_text=text,
                dialogue_duration_ms=duration_ms,
                offset_ms=cursor_ms,
                scene_id=scene_id,
                dialogue_id=dialogue.get("dialogue_id", dialogue_id),
            )

            dialogue_files.append(dialogue_path)
            cursor_ms += duration_ms + max(0, args.dialogue_pause_ms)

        if dialogue_files:
            scene_combined_path = scenes_dir / f"{scene_tag}.mp3"
            combine_audio_files(
                input_files=dialogue_files,
                output_file=scene_combined_path,
                pause_ms=args.dialogue_pause_ms,
            )
            scene_audio_files.append(scene_combined_path)

            if args.dialogue_pause_ms > 0:
                cursor_ms -= args.dialogue_pause_ms
            cursor_ms += max(0, args.scene_pause_ms)

    if not scene_audio_files:
        raise RuntimeError("No dialogue audio was generated; check scene dialogues.")

    full_audio_path = OUTPUT_DIR / video_slug / "voiceover.mp3"
    combine_audio_files(
        input_files=scene_audio_files,
        output_file=full_audio_path,
        pause_ms=args.scene_pause_ms,
    )

    timing_path = output_dir / "timing.json"
    save_timing(timing_path, timings)
    print(f"[OK] Saved timings to {timing_path}")

    story["voiceover_generated"] = True
    save_story(json_path, story)
    print(f"[OK] Updated voiceover_generated=true in {json_path.name}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate story voiceovers and word timings."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--input", help="Process a specific story JSON.")
    group.add_argument(
        "--auto",
        action="store_true",
        help="Automatically find and process pending stories.",
    )
    parser.add_argument("--max-stories", type=int, default=1)
    parser.add_argument("--dialogue-pause-ms", type=int, default=350)
    parser.add_argument("--scene-pause-ms", type=int, default=650)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Regenerate existing dialogue audio files.",
    )
    args = parser.parse_args()

    if args.max_stories < 1:
        parser.error("--max-stories must be at least 1.")

    if not args.auto and not args.input:
        parser.error("Provide --input or use --auto.")

    return args


def find_pending_stories() -> list[Path]:
    pending: list[Path] = []

    for file in sorted(DATA_DIR.glob("kids_*.json")):
        story = load_story(file)

        if(story.get("vidoe_id") != "kids_001_leo_magical_star"):
            continue

        # if story.get("voiceover_generated", False):
        #     print(f"[SKIP] Already generated: {file.name}")
        #     continue

        pending.append(file)

    return pending


async def main() -> None:
    args = parse_args()

    if args.auto:
        pending = find_pending_stories()[:args.max_stories]

        if not pending:
            print("[INFO] No pending stories found.")
            return

        print(f"Found {len(pending)} pending story/stories (processing up to {args.max_stories}).")

        for file in pending:
            print("\n" + "=" * 50)
            print(f"Processing: {file.name}")
            print("=" * 50)

            args.input = str(file)
            await run(args)

    else:
        await run(args)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Existing audio files have been kept.")
        raise SystemExit(130)
    except Exception as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        raise SystemExit(1)