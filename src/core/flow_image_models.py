"""Flow image catalog verified against the 2026-12-09 page and manual captures.

Resolution is a native generation field only for Nano Banana 3. Older models
continue to use the separately authenticated SPrCad upscale operation.
"""

# Public suffix: (ratio, protobuf enum name, protobuf value).
FLOW_IMAGE_ASPECTS = {
    "square": ("1:1", "IMAGE_ASPECT_RATIO_SQUARE", 1),
    "portrait": ("9:16", "IMAGE_ASPECT_RATIO_PORTRAIT", 2),
    "landscape": ("16:9", "IMAGE_ASPECT_RATIO_LANDSCAPE", 3),
    "three-four": ("3:4", "IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR", 4),
    "four-three": ("4:3", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_THREE", 5),
    "two-three": ("2:3", "IMAGE_ASPECT_RATIO_PORTRAIT_TWO_THREE", 6),
    "three-two": ("3:2", "IMAGE_ASPECT_RATIO_LANDSCAPE_THREE_TWO", 7),
    "four-five": ("4:5", "IMAGE_ASPECT_RATIO_PORTRAIT_FOUR_FIVE", 8),
    "five-four": ("5:4", "IMAGE_ASPECT_RATIO_LANDSCAPE_FIVE_FOUR", 9),
    "ultrawide": ("21:9", "IMAGE_ASPECT_RATIO_ULTRAWIDE", 10),
    "one-four": ("1:4", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_FOUR", 11),
    "four-one": ("4:1", "IMAGE_ASPECT_RATIO_LANDSCAPE_FOUR_ONE", 12),
    "one-eight": ("1:8", "IMAGE_ASPECT_RATIO_PORTRAIT_ONE_EIGHT", 13),
    "eight-one": ("8:1", "IMAGE_ASPECT_RATIO_LANDSCAPE_EIGHT_ONE", 14),
}
LEGACY_IMAGE_ASPECTS = ("landscape", "portrait", "square", "four-three", "three-four")
FLOW_IMAGE_FAMILIES = {
    "nano-banana-3": {"model_name": "BELUGA_THINKING_MED", "sizes": ("1k", "2k"),
                      "aspects": tuple(FLOW_IMAGE_ASPECTS), "max_images": 14},
    "nano-banana-2.1": {"model_name": "BELUGA", "sizes": ("1k", "2k", "4k"),
                        "aspects": LEGACY_IMAGE_ASPECTS, "max_images": 10},
    "nano-banana-2-lite": {"model_name": "HARBOR_SEAL", "sizes": ("1k", "2k", "4k"),
                           "aspects": LEGACY_IMAGE_ASPECTS, "max_images": 10},
}


def flow_image_model_configs():
    models = {}
    for family, spec in FLOW_IMAGE_FAMILIES.items():
        for aspect in spec["aspects"]:
            for size in spec["sizes"]:
                entry = {"type": "image", "model_name": spec["model_name"],
                         "aspect_ratio": FLOW_IMAGE_ASPECTS[aspect][1],
                         "native_image_only": True, "max_images": spec["max_images"]}
                if family == "nano-banana-3":
                    entry["image_resolution"] = size
                elif size != "1k":
                    entry["upsample"] = f"UPSAMPLE_IMAGE_RESOLUTION_{size.upper()}"
                models[f"{family}-{aspect}" + (f"-{size}" if size != "1k" else "")] = entry
                if aspect == "landscape":
                    models[f"{family}-{size}"] = dict(entry)
                    if size == "1k":
                        models[family] = dict(entry)
    return models


def is_flow_image_model(model):
    if not isinstance(model, str):
        return False
    return any(model == family or model.startswith(family + "-") for family in FLOW_IMAGE_FAMILIES)
