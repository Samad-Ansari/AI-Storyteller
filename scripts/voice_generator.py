import argparse
import asyncio
import json
import re
import shutil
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
    """Generate dialogue MP3 and save Edge TTS word-boundary timestamps beside it."""
    timing_path = output_path.with_suffix(".timing.json")

    if (
        output_path.exists()
        and output_path.stat().st_size > 0
        and timing_path.exists()
        and timing_path.stat().st_size > 0
        and not overwrite
    ):
        print(f"  [REUSE] {output_path.name} (audio + word timings)")
        return False

    output_path.parent.mkdir(parents=True, exist_ok=True)

    for attempt in range(1, retries + 1):
        try:
            communicate = edge_tts.Communicate(
                text=text,
                voice=profile["voice"],
                rate=profile.get("rate", "+0%"),
                pitch=profile.get("pitch", "+0Hz"),
                boundary="WordBoundary",
            )

            audio_parts = []
            word_boundaries = []

            async for chunk in communicate.stream():
                chunk_type = chunk.get("type")

                if chunk_type == "audio":
                    audio_parts.append(chunk.get("data", b""))
                elif chunk_type == "WordBoundary":
                    try:
                        offset_ticks = int(chunk["offset"])
                        duration_ticks = int(chunk["duration"])
                        word_text = str(chunk.get("text", "")).strip()
                    except (KeyError, TypeError, ValueError):
                        continue

                    if word_text and duration_ticks > 0:
                        # Edge TTS offsets/durations use 100-nanosecond ticks.
                        word_boundaries.append({
                            "text": word_text,
                            "start": round(offset_ticks / 10_000_000, 4),
                            "end": round((offset_ticks + duration_ticks) / 10_000_000, 4),
                        })

            if not audio_parts:
                raise RuntimeError("Edge TTS returned no audio data.")
            if not word_boundaries:
                raise RuntimeError(
                    "Edge TTS returned no WordBoundary events; refusing to create estimated timings."
                )

            temp_audio = output_path.with_suffix(".tmp.mp3")
            with temp_audio.open("wb") as audio_file:
                for part in audio_parts:
                    audio_file.write(part)
            temp_audio.replace(output_path)

            temp_timing = timing_path.with_suffix(".tmp")
            with temp_timing.open("w", encoding="utf-8") as timing_file:
                json.dump(word_boundaries, timing_file, indent=2, ensure_ascii=False)
            temp_timing.replace(timing_path)

            print(
                f"  [OK] {output_path.name} | "
                f"{len(word_boundaries)} word boundaries"
            )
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
    dialogue_audio_path: Path,
    offset_ms: int,
    scene_id: int,
    dialogue_id: str,
) -> None:
    """Append actual Edge TTS word boundaries shifted onto the full-story timeline."""
    timing_path = dialogue_audio_path.with_suffix(".timing.json")
    if not timing_path.exists():
        raise FileNotFoundError(
            f"Missing word-boundary sidecar: {timing_path}. "
            "Regenerate this dialogue audio with the updated voice generator."
        )

    with timing_path.open("r", encoding="utf-8") as file:
        local_timings = json.load(file)

    if not isinstance(local_timings, list) or not local_timings:
        raise RuntimeError(f"No word boundaries found in {timing_path}")

    offset_seconds = offset_ms / 1000.0
    for item in local_timings:
        word = str(item.get("text", "")).strip()
        try:
            local_start = float(item["start"])
            local_end = float(item["end"])
        except (KeyError, TypeError, ValueError):
            continue

        if not word or local_start < 0 or local_end <= local_start:
            continue

        timings.append({
            "text": word,
            "start": round(offset_seconds + local_start, 4),
            "end": round(offset_seconds + local_end, 4),
            "scene_id": scene_id,
            "dialogue_id": dialogue_id,
            "timing_source": "edge_tts_word_boundary_v1",
        })

    if not any(
        item.get("scene_id") == scene_id and item.get("dialogue_id") == dialogue_id
        for item in timings
    ):
        raise RuntimeError(
            f"No valid aligned words for scene {scene_id}, dialogue {dialogue_id}."
        )


def discover_pending_stories() -> list[Path]:
    """Find story JSON files whose images are ready but voiceover is pending."""
    candidates = sorted(DATA_DIR.rglob("*.json"))
    pending: list[Path] = []

    for json_path in candidates:
        # Ignore generated metadata/timing files and malformed/non-story JSON.
        try:
            with json_path.open("r", encoding="utf-8") as file:
                story = json.load(file)
        except (OSError, json.JSONDecodeError) as error:
            print(f"[SKIP] {json_path.relative_to(BASE_DIR)}: cannot read JSON ({error})")
            continue

        if not isinstance(story, dict):
            continue
        if not all(field in story for field in ("video_id", "voice_profiles", "scenes")):
            continue

        if story.get("image_generated") is not True:
            continue
        if story.get("voiceover_generated") is True:
            continue

        pending.append(json_path)

    return pending


async def run_story(json_path: Path, args: argparse.Namespace) -> bool:
    json_path = json_path.resolve() if json_path.is_absolute() else (BASE_DIR / json_path).resolve()

    if not json_path.is_file():
        raise FileNotFoundError(f"Story JSON not found: {json_path}")

    story = load_story(json_path)

    if (
        story.get("voiceover_generated", False)
        and story.get("timing_version") == "edge_tts_word_boundary_v1"
        and not args.overwrite
        and not args.realign
    ):
        print(f"[SKIP] Voiceover and aligned timings already generated: {story.get('title', json_path.stem)}")
        return

    if not shutil.which("ffmpeg"):
        raise RuntimeError("FFmpeg is not installed or not available in PATH.")

    video_id = safe_name(story["video_id"], "story")
    story_output = OUTPUT_DIR / video_id
    dialogue_root = story_output / "audio" / "dialogue"
    scene_root = story_output / "audio" / "scenes"

    story_output.mkdir(parents=True, exist_ok=True)

    final_output = story_output / "voiceover.mp3"
    timing_path = story_output / "timing.json"

    story["voiceover_generated"] = False
    save_story(json_path, story)

    print(f"\nStory: {story.get('title', video_id)}")
    print(f"Output: {story_output}")
    print("-" * 50)

    scene_audio_files = []
    timings = []
    global_offset_ms = 0
    valid_scene_count = 0

    for scene_position, scene in enumerate(story["scenes"], start=1):
        scene_id = int(scene.get("scene_id", scene_position))
        scene_name = f"scene_{scene_id:03d}"
        dialogues = scene.get("dialogues", [])

        if not dialogues:
            print(f"[SKIP] {scene_name}: no dialogues")
            continue

        print(f"\nGenerating {scene_name}")
        dialogue_files = []
        valid_dialogues = []

        for dialogue in dialogues:
            dialogue_id = safe_name(dialogue.get("dialogue_id"), "dialogue")
            text = str(dialogue.get("text", "")).strip()

            if not text:
                print(f"  [SKIP] {dialogue_id}: empty dialogue")
                continue

            profile_id = dialogue.get("voice_profile_id")
            profile = story["voice_profiles"].get(profile_id)

            if not profile:
                raise ValueError(
                    f"Voice profile '{profile_id}' not found "
                    f"in {scene_name}/{dialogue_id}."
                )

            output_file = dialogue_root / scene_name / f"{dialogue_id}.mp3"

            await generate_dialogue_audio(
                text=text,
                profile=profile,
                output_path=output_file,
                overwrite=args.overwrite,
                retries=args.retries,
            )

            duration_ms = audio_duration_ms(output_file)
            dialogue_files.append(output_file)
            valid_dialogues.append({
                "id": dialogue_id,
                "text": text,
                "duration_ms": duration_ms,
                "audio_path": output_file,
            })

        if not dialogue_files:
            print(f"[SKIP] {scene_name}: no usable dialogue audio")
            continue

        # Rebuild scene audio from the dialogue clips so its pauses always
        # match the timeline written below, even when dialogue MP3s are reused.
        scene_output = scene_root / f"{scene_name}.mp3"
        combine_audio_files(
            input_files=dialogue_files,
            output_file=scene_output,
            pause_ms=args.dialogue_pause_ms,
        )
        scene_audio_files.append(scene_output)
        valid_scene_count += 1

        scene_offset_ms = global_offset_ms

        for dialogue_index, item in enumerate(valid_dialogues):
            add_dialogue_word_timings(
                timings=timings,
                dialogue_audio_path=item["audio_path"],
                offset_ms=global_offset_ms,
                scene_id=scene_id,
                dialogue_id=item["id"],
            )

            global_offset_ms += item["duration_ms"]

            if dialogue_index < len(valid_dialogues) - 1:
                global_offset_ms += args.dialogue_pause_ms

        scene_duration_ms = audio_duration_ms(scene_output)
        expected_scene_duration = global_offset_ms - scene_offset_ms

        if abs(scene_duration_ms - expected_scene_duration) > 100:
            raise RuntimeError(
                f"{scene_name} timeline mismatch: audio={scene_duration_ms}ms, "
                f"timeline={expected_scene_duration}ms."
            )

        # Add the same inter-scene silence used when combining scene MP3s.
        if scene_position < len(story["scenes"]):
            later_scenes = story["scenes"][scene_position:]
            if any(scene_item.get("dialogues") for scene_item in later_scenes):
                global_offset_ms += args.scene_pause_ms

    if not scene_audio_files:
        raise RuntimeError("No scene audio was generated. Check your JSON dialogues.")

    # Rebuild the final voiceover from the scene files. This guarantees that
    # timing.json and voiceover.mp3 use the same scene-pause configuration.
    combine_audio_files(
        input_files=scene_audio_files,
        output_file=final_output,
        pause_ms=args.scene_pause_ms,
    )

    if not final_output.exists() or final_output.stat().st_size == 0:
        raise RuntimeError("Final voiceover MP3 was not created.")

    actual_duration_ms = audio_duration_ms(final_output)
    if abs(actual_duration_ms - global_offset_ms) > 150:
        raise RuntimeError(
            f"Final timing mismatch: voiceover={actual_duration_ms}ms, "
            f"timeline={global_offset_ms}ms."
        )

    save_timing(timing_path, timings)

    if not timings:
        raise RuntimeError("No word timings were generated.")

    story["voiceover_generated"] = True
    story["timing_generated"] = True
    story["timing_version"] = "edge_tts_word_boundary_v1"
    story["captions_generated"] = False
    story["video_generated"] = False
    save_story(json_path, story)

    print("\n" + "=" * 50)
    print("VOICEOVER GENERATION COMPLETE")
    print(f"Final audio: {final_output}")
    print(f"Timing file: {timing_path}")
    print(f"Word timing entries: {len(timings)}")
    print(f"Audio duration: {actual_duration_ms / 1000:.2f}s")
    print("JSON flags updated: voiceover_generated = true, timing_generated = true")
    print("Word timings: captured from Edge TTS WordBoundary events (not estimated).")
    print("=" * 50)
    return True


async def run(args: argparse.Namespace) -> None:
    if args.auto:
        if not DATA_DIR.is_dir():
            raise FileNotFoundError(f"Story data directory not found: {DATA_DIR}")

        pending = discover_pending_stories()
        if not pending:
            print("[INFO] No stories are ready for voiceover generation.")
            return

        selected = pending[:args.max_stories]
        print(f"Found {len(pending)} pending story/stories; processing {len(selected)}.")

        for index, json_path in enumerate(selected, start=1):
            print(f"\n[{index}/{len(selected)}] Processing: {json_path.relative_to(BASE_DIR)}")
            await run_story(json_path, args)
        return

    if not args.input:
        raise ValueError("Provide --input STORY.json or use --auto.")

    await run_story(Path(args.input), args)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate story voiceovers and accurate Edge TTS word-boundary timings."
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--input",
        help="Process one specific story JSON file.",
    )
    mode.add_argument(
        "--auto",
        action="store_true",
        help="Automatically process stories with images generated and voiceover pending.",
    )
    parser.add_argument(
        "--max-stories",
        type=int,
        default=1,
        help="Maximum number of pending stories to process in automatic mode (default: 1).",
    )
    parser.add_argument("--dialogue-pause-ms", type=int, default=350)
    parser.add_argument("--scene-pause-ms", type=int, default=650)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Regenerate existing dialogue audio files and word-boundary timings.",
    )
    parser.add_argument(
        "--realign",
        action="store_true",
        help="Rebuild the full voiceover and word timings from cached dialogue audio.",
    )
    args = parser.parse_args()

    if args.max_stories < 1:
        parser.error("--max-stories must be at least 1")
    if not args.auto and args.max_stories != 1:
        parser.error("--max-stories can only be used with --auto")

    return args


if __name__ == "__main__":
    try:
        asyncio.run(run(parse_args()))
    except KeyboardInterrupt:
        print("\nInterrupted. Existing audio files have been kept.")
        raise SystemExit(130)
    except Exception as error:
        print(f"\nERROR: {error}", file=sys.stderr)
        raise SystemExit(1)
