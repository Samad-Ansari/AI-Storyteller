import os
import json
import base64
import hashlib
import random
import re
import time
import requests

from io import BytesIO
from pathlib import Path
from PIL import Image, ImageOps
from dotenv import load_dotenv


# --------------------------------------------------
# PATHS AND CONFIGURATION
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
OUTPUT_DIR = BASE_DIR / "output"

load_dotenv(BASE_DIR / ".env")

ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID")
API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN")

DEFAULT_MODEL = "@cf/black-forest-labs/flux-1-schnell"
DEFAULT_WIDTH = 1920
DEFAULT_HEIGHT = 1080
REFERENCE_SIZE = (1024, 1024)
IMAGE_QUALITY = 92
REQUEST_TIMEOUT = 240
MAX_STORIES_PER_RUN = int(os.getenv("MAX_STORIES_PER_RUN", "3"))
MAX_PROMPT_LENGTH = 2000
MAX_REFERENCES_PER_SCENE = 8
MAX_RETRIES = 3

API_URL = (
    f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
    f"/ai/run/{DEFAULT_MODEL}"
)

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


# --------------------------------------------------
# JSON HELPERS
# --------------------------------------------------

def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    temp_path = path.with_suffix(".tmp")
    with open(temp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    temp_path.replace(path)


def get_image_settings(data):
    settings = data.get("image_generation", {})
    model = settings.get("model", DEFAULT_MODEL)
    return settings, model


# --------------------------------------------------
# IMAGE DIMENSIONS
# --------------------------------------------------

def get_image_dimensions(data):
    ratio = str(data.get("aspect_ratio", "16:9")).strip().lower()
    match = re.match(r"^(\d+(?:\.\d+)?)\s*:\s*(\d+(?:\.\d+)?)$", ratio)

    if not match:
        print(f"[WARNING] Unknown aspect_ratio '{ratio}'. Using 16:9.")
        return DEFAULT_WIDTH, DEFAULT_HEIGHT

    width_ratio = float(match.group(1))
    height_ratio = float(match.group(2))

    if width_ratio <= 0 or height_ratio <= 0:
        return DEFAULT_WIDTH, DEFAULT_HEIGHT

    if width_ratio > height_ratio:
        width, height = 1920, int(1920 * height_ratio / width_ratio)
    elif width_ratio < height_ratio:
        height, width = 1920, int(1920 * width_ratio / height_ratio)
    else:
        width = height = 1440

    # Keep dimensions within the model's supported maximum.
    width = max(256, min(2048, width))
    height = max(256, min(2048, height))
    return width, height


# --------------------------------------------------
# SCENE HELPERS
# --------------------------------------------------

def get_scene_id(scene, index):
    return scene.get("scene_id", scene.get("scene_number", index))


def get_scene_number(scene, index):
    try:
        return int(get_scene_id(scene, index))
    except (TypeError, ValueError):
        return index


def get_image_path(video_output, scene, index):
    return video_output / f"scene_{get_scene_number(scene, index):03d}.jpg"


def get_character_paths(video_output, character):
    character_id = str(character.get("id", "character")).strip()
    safe_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", character_id)
    character_dir = video_output / "characters"
    return (
        character_dir / f"{safe_id}.jpg",
        character_dir / f"{safe_id}.json"
    )


# --------------------------------------------------
# CLOUDFLARE IMAGE API
# --------------------------------------------------

def image_to_data_uri(image_path, max_side=1600):
    with Image.open(image_path) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=88, optimize=True)

    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def decode_image_result(result):
    if not isinstance(result, dict):
        raise RuntimeError(f"Invalid Cloudflare result: {str(result)[:1000]}")

    image_value = result.get("image")

    if not image_value:
        raise RuntimeError(
            f"Cloudflare response did not contain result.image: {str(result)[:1000]}"
        )

    if isinstance(image_value, str):
        if image_value.startswith(("https://", "http://")):
            response = requests.get(image_value, timeout=REQUEST_TIMEOUT)
            response.raise_for_status()
            image_data = response.content
        else:
            if image_value.startswith("data:") and "," in image_value:
                image_value = image_value.split(",", 1)[1]
            image_data = base64.b64decode(image_value)

        return Image.open(BytesIO(image_data)).convert("RGB")

    raise RuntimeError("Unsupported Cloudflare image response format.")

def generate_image(prompt, width, height, model, reference_images=None):
    if not ACCOUNT_ID or not API_TOKEN:
        raise RuntimeError(
            "Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN in .env."
        )

    url = (
        f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}"
        f"/ai/run/{model}"
    )

    payload = {
        "prompt": prompt
    }


    headers = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json"
    }

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = requests.post(
                url,
                headers=headers,
                json=payload,
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code == 400:
                raise RuntimeError(
                    f"Cloudflare rejected the model/request (HTTP 400): "
                    f"{response.text[:2000]}. Check model availability and "
                    f"its input schema."
                )

            if response.status_code in (401, 403):
                raise RuntimeError(
                    f"Cloudflare authentication/permission error "
                    f"(HTTP {response.status_code}): {response.text[:2000]}"
                )

            if response.status_code != 200:
                raise RuntimeError(
                    f"Cloudflare HTTP {response.status_code}: "
                    f"{response.text[:2000]}"
                )

            result = response.json()

            if result.get("success") is False:
                raise RuntimeError(
                    f"Cloudflare generation failed: "
                    f"{str(result.get('errors', result))[:2000]}"
                )

            return decode_image_result(result.get("result", {}))

        except Exception as exc:
            if isinstance(exc, RuntimeError) and (
                "HTTP 400" in str(exc)
                or "HTTP 401" in str(exc)
                or "HTTP 403" in str(exc)
            ):
                raise

            if attempt == MAX_RETRIES:
                raise RuntimeError(
                    f"Image generation failed after {MAX_RETRIES} attempts: {exc}"
                ) from exc

            wait_seconds = attempt * 5
            print(f"[RETRY] Attempt {attempt}/{MAX_RETRIES}: {exc}")
            time.sleep(wait_seconds)


# --------------------------------------------------
# CHARACTER REFERENCES
# --------------------------------------------------

def get_character_signature(data, character):
    signature_data = {
        "id": character.get("id"),
        "name": character.get("name"),
        "visual_profile": character.get("visual_profile", ""),
        "consistency_rules": character.get("consistency_rules", ""),
        "reference_generation_prompt": character.get("reference_generation_prompt", ""),
        "visual_style": data.get("visual_style", "")
    }

    raw = json.dumps(signature_data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_reference_prompt(data, character):
    settings, _ = get_image_settings(data)
    visual_style = data.get(
        "visual_style",
        "Colorful cinematic 3D children's storybook animation"
    )

    base_prompt = (
        character.get("reference_generation_prompt")
        or character.get("visual_profile")
        or character.get("consistency_rules")
        or f"Create a character reference image for {character.get('name', character.get('id', 'the character'))}."
    )

    return (
        f"{base_prompt}\n\n"
        f"VISUAL STYLE: {visual_style}. "
        "Create one clear, polished character reference image. "
        "Show the complete character, with its defining face, colors, proportions, "
        "clothing or accessories clearly visible. Neutral readable pose, simple "
        "uncluttered softly lit background. No other characters. "
        "No words, letters, labels, captions, logos or watermark."
    )[:MAX_PROMPT_LENGTH]


def character_reference_is_valid(data, character, video_output):
    image_path, metadata_path = get_character_paths(video_output, character)

    if not image_path.exists() or image_path.stat().st_size < 1000:
        return False

    settings, _ = get_image_settings(data)
    if not settings.get("regenerate_references_on_profile_change", True):
        return True

    if not metadata_path.exists():
        return False

    try:
        metadata = load_json(metadata_path)
        return metadata.get("signature") == get_character_signature(data, character)
    except Exception:
        return False


def ensure_character_references(data, video_output, model):
    settings, _ = get_image_settings(data)

    if not settings.get("generate_character_references", True):
        print("[CHARACTERS] Automatic reference generation disabled.")
        return {}

    references = {}
    characters = data.get("characters", [])

    if not characters:
        print("[CHARACTERS] No character profiles found.")
        return references

    for character in characters:
        character_id = character.get("id")
        if not character_id:
            print("[WARNING] Character without an id; skipping reference.")
            continue

        image_path, metadata_path = get_character_paths(video_output, character)
        image_path.parent.mkdir(parents=True, exist_ok=True)

        if character_reference_is_valid(data, character, video_output):
            print(f"[CHARACTER] Reusing reference: {character_id}")
            references[character_id] = image_path
            continue

        prompt = build_reference_prompt(data, character)
        print(f"[CHARACTER] Generating reference: {character.get('name', character_id)}")

        try:
            image = generate_image(
                prompt=prompt,
                width=REFERENCE_SIZE[0],
                height=REFERENCE_SIZE[1],
                model=model
            )
            image.save(image_path, format="JPEG", quality=IMAGE_QUALITY, optimize=True)

            metadata = {
                "character_id": character_id,
                "character_name": character.get("name", character_id),
                "signature": get_character_signature(data, character),
                "model": model,
                "reference_image": image_path.name
            }
            save_json(metadata_path, metadata)

            references[character_id] = image_path
            print(f"[SUCCESS] Character reference saved: {image_path}")

        except Exception as exc:
            print(f"[ERROR] Character reference {character_id}: {exc}")
            # Do not silently claim identity references were generated.
            # Scene generation can still continue using written visual profiles.

    return references


# --------------------------------------------------
# SCENE PROMPTS AND REFERENCE SELECTION
# --------------------------------------------------

def get_character_descriptions(data, scene):
    profiles = {
        character["id"]: character
        for character in data.get("characters", [])
        if character.get("id")
    }

    descriptions = []

    for character_id in scene.get("characters", []):
        character = profiles.get(character_id)

        if not character:
            print(f"[WARNING] Character profile not found: {character_id}")
            continue

        description = (
            f"{character.get('name', character_id)}: "
            f"{character.get('visual_profile', '')} "
            f"{character.get('consistency_rules', '')}"
        ).strip()

        if description:
            descriptions.append(description)

    return descriptions


def build_image_prompt(data, scene):
    scene_prompt = str(scene.get("image_prompt", "")).strip()

    scene_prompt = re.sub(
        r",?\s*(vertical\s*9:16|portrait)\s*composition",
        "",
        scene_prompt,
        flags=re.IGNORECASE
    )
    scene_prompt = re.sub(r"\s+", " ", scene_prompt).strip(" ,")

    descriptions = get_character_descriptions(data, scene)
    character_text = ""

    if descriptions:
        character_text = (
            "\nCHARACTER IDENTITY - MATCH THE PROVIDED REFERENCE IMAGES:\n"
            + "\n".join(descriptions)
        )

    visual_style = data.get(
        "visual_style",
        "Colorful cinematic 3D children's storybook animation"
    )

    settings, _ = get_image_settings(data)
    no_text = settings.get("no_text", True)

    style_text = (
        f"\nVISUAL STYLE: {visual_style}. "
       "Maintain consistent character designs based on the detailed character descriptions. "
        "Preserve each character's exact species, face, colors, proportions, "
        "eyes, accessories and distinctive features. "
        "Follow the scene's described action, emotion, location and camera framing. "
        "Wide horizontal cinematic composition. "
        "Keep all important characters fully visible and correctly positioned. "
    )

    if no_text:
        style_text += "No text, no letters, no captions, no logos, no watermark."
    # Keep prompts within the FLUX.1 Schnell 2048-character limit.
    max_chars = 2000
    fixed_text = character_text + style_text
    available = max(0, max_chars - len(fixed_text))

    if available < 100:
        character_text = character_text[:500]
        fixed_text = character_text + style_text
        available = max(0, max_chars - len(fixed_text))

    return (scene_prompt[:available] + fixed_text)[:max_chars]


def get_scene_reference_images(data, scene, references):
    settings, _ = get_image_settings(data)

    if not settings.get("use_character_references_in_scenes", True):
        return []

    selected = []
    for character_id in scene.get("characters", []):
        image_path = references.get(character_id)
        if image_path and image_path.exists():
            selected.append(image_path)

    max_refs = min(
        MAX_REFERENCES_PER_SCENE,
        int(settings.get("maximum_references_per_scene", MAX_REFERENCES_PER_SCENE))
    )

    return [image_to_data_uri(path) for path in selected[:max_refs]]


# --------------------------------------------------
# PROCESS ONE STORY
# --------------------------------------------------

def process_story(json_path):
    data = load_json(json_path)

    video_id = data.get("video_id")
    if not video_id:
        raise ValueError(f"{json_path.name} is missing video_id.")

    video_output = OUTPUT_DIR / video_id
    video_output.mkdir(parents=True, exist_ok=True)

    settings, model = get_image_settings(data)
    width, height = get_image_dimensions(data)

    print(f"\nProcessing: {data.get('title', video_id)}")
    print(f"[MODEL] {model}")
    print(f"[SIZE] {width}x{height} ({data.get('aspect_ratio', '16:9')})")

    scenes = data.get("scenes", [])
    if not scenes:
        print("[ERROR] No scenes found.")
        return

    # Generate missing character references before scene images.
    references = ensure_character_references(data, video_output, model)

    for index, scene in enumerate(scenes, start=1):
        scene_id = get_scene_id(scene, index)
        image_path = get_image_path(video_output, scene, index)

        if scene.get("image_generated") and image_path.exists():
            print(f"[SKIP] Scene {scene_id}: Already generated")
            continue

        scene_prompt = scene.get("image_prompt")
        if not scene_prompt:
            print(f"[SKIP] Scene {scene_id}: Missing image_prompt")
            scene["image_generated"] = False
            save_json(json_path, data)
            continue

        try:
            print(f"[GENERATING] Scene {scene_id}")

            final_prompt = build_image_prompt(data, scene)
            reference_images = get_scene_reference_images(
                data,
                scene,
                references
            )

            if reference_images:
                print(
                    f"[REFERENCES] Scene {scene_id}: "
                    f"{len(reference_images)} character reference(s)"
                )

            image = generate_image(
                prompt=final_prompt,
                width=width,
                height=height,
                model=model,
                reference_images=reference_images
            )

            fitted = ImageOps.fit(
                image,
                (width, height),
                method=Image.Resampling.LANCZOS
            )

            fitted.save(
                image_path,
                format="JPEG",
                quality=IMAGE_QUALITY,
                optimize=True
            )

            scene["image_generated"] = True
            save_json(json_path, data)
            print(f"[SUCCESS] Saved {image_path}")

        except Exception as exc:
            scene["image_generated"] = False
            save_json(json_path, data)
            print(f"[ERROR] Scene {scene_id}: {exc}")

    all_generated = all(
        scene.get("image_generated", False)
        and get_image_path(video_output, scene, index).exists()
        for index, scene in enumerate(scenes, start=1)
    )

    data["slides_generated"] = all_generated
    save_json(json_path, data)

    print(f"[DONE] Story: {video_id}")
    print(f"[STATUS] Slides generated: {all_generated}")


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def story_has_pending_work(json_path):
    data = load_json(json_path)
    video_id = data.get("video_id")

    if not video_id:
        return False

    video_output = OUTPUT_DIR / video_id
    scenes = data.get("scenes", [])

    for index, scene in enumerate(scenes, start=1):
        image_path = get_image_path(video_output, scene, index)
        if not scene.get("image_generated", False) or not image_path.exists():
            return True

    settings, _ = get_image_settings(data)
    if settings.get("generate_character_references", True):
        for character in data.get("characters", []):
            if not character_reference_is_valid(data, character, video_output):
                return True

    return False


def main():
    if not ACCOUNT_ID or not API_TOKEN:
        raise RuntimeError(
            "Missing CLOUDFLARE_ACCOUNT_ID or CLOUDFLARE_API_TOKEN in .env."
        )

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    json_files = sorted(DATA_DIR.glob("*.json"))
    if not json_files:
        print("[INFO] No JSON files found.")
        return

    pending_files = []

    for json_path in json_files:
        try:
            if story_has_pending_work(json_path):
                pending_files.append(json_path)
        except Exception as exc:
            print(f"[ERROR] {json_path.name}: {exc}")

    selected_files = pending_files[:MAX_STORIES_PER_RUN]

    if not selected_files:
        print("[INFO] No pending stories found.")
        return

    print(
        f"[INFO] Processing {len(selected_files)} stories "
        f"(maximum {MAX_STORIES_PER_RUN} per run)."
    )

    for json_path in selected_files:
        try:
            process_story(json_path)
        except Exception as exc:
            print(f"[ERROR] {json_path.name}: {exc}")

    print("\nImage generation completed.")


if __name__ == "__main__":
    main()
