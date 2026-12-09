"""Public Omni 1.2 request selection; upstream modes retain their own semantics."""
import json
import math

PUBLIC_MODEL = "omni-flash-1.2"


def plan_request(payload):
    def parsed(value):
        if isinstance(value, str) and value.lstrip().startswith(("[", "{")):
            try:
                return json.loads(value)
            except ValueError:
                pass
        return value

    def urls(value):
        value = parsed(value)
        if isinstance(value, list):
            return [url for item in value for url in urls(item)]
        if isinstance(value, dict):
            for key in ("url", "uri", "image_url", "video_url"):
                if key in value:
                    return urls(value[key])
            return []
        return [value.strip()] if isinstance(value, str) and value.strip() else []

    slots = {"images": [], "videos": [], "first": [], "last": []}
    def add(slot, value):
        for url in urls(value):
            if url not in slots[slot]:
                slots[slot].append(url)

    for key in ("images", "image_urls", "image", "image_url", "reference_images", "reference_image_urls", "reference_image", "reference_image_url"):
        add("images", payload.get(key))
    for key in ("videos", "video_urls", "video", "video_url", "reference_videos"):
        add("videos", payload.get(key))
    for key in ("input_reference", "first_frame", "first_frame_url", "first_image_url", "start_image_url"):
        add("first", payload.get(key))
    for key in ("end_image_url", "last_image_url", "last_frame", "last_frame_url", "end_frame_url"):
        add("last", payload.get(key))
    texts = []
    content = parsed(payload.get("content")) or []
    if isinstance(content, str):
        texts.append(content)
        content = []
    if isinstance(content, dict):
        content = [content]
    for item in content:
        if not isinstance(item, dict):
            raise ValueError("content items must be objects")
        kind = item.get("type")
        role = str(item.get("role") or "").lower()
        if kind in {"text", "input_text"}:
            texts.append(str(item.get("text") or ""))
        elif kind in {"image_url", "input_image", "image"}:
            slot = "first" if role in {"first_frame", "start_frame"} else "last" if role in {"last_frame", "end_frame"} else "images"
            add(slot, item.get("image_url") or item.get("url"))
        elif kind in {"video_url", "input_video", "video"}:
            add("videos", item.get("video_url") or item.get("url"))
        else:
            raise ValueError("omni-flash-1.2 accepts text, image and video references")
    prompt = str(payload.get("prompt") or "\n".join(texts)).strip()
    if not prompt:
        raise ValueError("prompt is required")
    raw_seconds = payload.get("seconds", payload.get("duration", 4))
    if isinstance(raw_seconds, bool):
        raise ValueError("duration must be an integer from 4 to 15 seconds")
    try:
        seconds = float(raw_seconds)
    except (TypeError, ValueError):
        seconds = float("nan")
    if not math.isfinite(seconds) or not seconds.is_integer() or not 4 <= seconds <= 15:
        raise ValueError("duration must be an integer from 4 to 15 seconds")
    seconds = int(seconds)
    resolution = str(payload.get("resolution") or "720p").lower()
    if resolution != "720p":
        raise ValueError("omni-flash-1.2 uses 720p output")
    ratio = payload.get("ratio") or payload.get("aspect_ratio") or payload.get("aspectRatio")
    if not ratio:
        ratio = {"720x1280": "9:16", "1280x720": "16:9"}.get(str(payload.get("size")), "16:9")
    if ratio not in {"16:9", "9:16"}:
        raise ValueError("omni-flash-1.2 supports 16:9 and 9:16")
    raw_mode = payload.get("mode") or payload.get("video_mode") or payload.get("generation_type") or payload.get("video_type") or "auto"
    mode = str(raw_mode).lower().replace("-", "_")
    modes = {"auto": "auto", "t2v": "t2v", "text_to_video": "t2v", "text2video": "t2v",
             "i2v": "i2v", "image_to_video": "i2v", "first_last": "i2v", "first_last_frame": "i2v",
             "r2v": "r2v", "reference": "r2v", "reference_to_video": "r2v", "reference_material": "r2v"}
    if mode not in modes:
        raise ValueError("mode must be auto, t2v, i2v or r2v; reference video is not video editing")
    mode = modes[mode]
    if mode == "auto":
        mode = "i2v" if slots["first"] or slots["last"] else "r2v" if slots["images"] or slots["videos"] else "t2v"
    if mode == "i2v":
        if slots["videos"]:
            raise ValueError("first/last frame mode does not accept reference videos")
        if slots["first"] or slots["last"]:
            if len(slots["first"]) != 1 or len(slots["last"]) > 1 or slots["images"]:
                raise ValueError("provide one first frame and optionally one last frame, without reference images")
            images = slots["first"] + slots["last"]
        else:
            images = slots["images"]
        if not 1 <= len(images) <= 2:
            raise ValueError("first/last frame mode needs one or two images")
        if len(images) == 2 and seconds > 10:
            raise ValueError("Flow currently supports first-and-last frames only through 10 seconds")
        variant = "i2v_fl" if len(images) == 2 else "i2v"
    else:
        if slots["first"] or slots["last"]:
            raise ValueError("frame roles require first/last frame mode")
        images = slots["images"]
        if mode == "t2v" and (images or slots["videos"]):
            raise ValueError("text-to-video does not accept reference media")
        if mode == "r2v" and not (images or slots["videos"]):
            raise ValueError("reference mode needs image or video references")
        variant = mode
    if len(slots["videos"]) > 1:
        raise ValueError("Flow currently supports one source video per reference generation")
    max_images = 5 if slots["videos"] else 10
    if len(images) > max_images:
        raise ValueError(f"This Omni 1.2 mode accepts at most {max_images} images")
    model = f"omni12_edit_{seconds}s" if slots["videos"] else f"macaron_cookie_{variant}_{seconds}s"
    return {"model": model, "prompt": prompt,
            "images": images, "videos": slots["videos"], "seconds": seconds,
            "aspect_ratio": "VIDEO_ASPECT_RATIO_PORTRAIT" if ratio == "9:16" else "VIDEO_ASPECT_RATIO_LANDSCAPE"}
