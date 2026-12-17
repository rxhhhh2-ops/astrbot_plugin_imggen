# -*- coding: utf-8 -*-
"""按模型自动附加正/负面提示词预设。

目前内置：
- NovelAI / NAI 系列：自动使用英文质量词与英文负面词，并强制风格模板走英文映射；
- Pony 系列：自动使用 score_* 质量词与英文负面词。

非标签型模型（gpt-image / dall-e / flux 等）不附加额外标签，保持自然语言提示。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPromptPreset:
    id: str
    name: str
    patterns: tuple[str, ...]
    positive: tuple[str, ...]
    negative: tuple[str, ...]
    english_only: bool = False


# 常见 NovelAI / Pony 负面词（纯英文）
_ANIME_NEGATIVE = (
    "lowres",
    "bad anatomy",
    "bad hands",
    "text",
    "error",
    "missing fingers",
    "extra digit",
    "fewer digits",
    "cropped",
    "worst quality",
    "low quality",
    "normal quality",
    "jpeg artifacts",
    "signature",
    "watermark",
    "username",
    "blurry",
)

_BUILTIN_PRESETS: tuple[ModelPromptPreset, ...] = (
    ModelPromptPreset(
        id="novelai",
        name="NovelAI",
        patterns=(
            "novelai",
            "novel-ai",
            "novel_ai",
            "nai-diffusion",
            "nai_diffusion",
            "nai-",
            "nai_",
        ),
        positive=(
            "masterpiece",
            "best quality",
            "very aesthetic",
            "absurdres",
        ),
        negative=_ANIME_NEGATIVE,
        english_only=True,
    ),
    ModelPromptPreset(
        id="pony",
        name="Pony",
        patterns=("pony", "ponyxl", "pony-diffusion", "pony_diffusion"),
        positive=(
            "score_9",
            "score_8_up",
            "score_7_up",
            "source_anime",
        ),
        negative=_ANIME_NEGATIVE,
        english_only=True,
    ),
)

# 内置风格的英文模板（NovelAI/Pony 等标签型模型使用，避免中文混入）
STYLE_EN: dict[str, tuple[str, str]] = {
    "general": (
        "high quality illustration, complete composition, clear subject, natural lighting, rich details",
        "low resolution, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "anime": (
        "Japanese anime illustration, refined line art, cel shading, clean vibrant colors",
        "photorealistic, 3d render, broken face, extra fingers, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "chibi": (
        "chibi cute cartoon style, big head small body, rounded shapes, bright soft colors",
        "realistic, horror, sharp lines, gore",
    ),
    "manga": (
        "black and white manga style, screentone shading, strong contrast, clean ink lines",
        "color, photorealistic, blurry lines",
    ),
    "pixel": (
        "pixel art, 16-bit retro game, crisp pixels, limited palette",
        "photorealistic, smooth gradients, blurry",
    ),
    "guofeng": (
        "Chinese ink wash painting, rice paper texture, negative space, natural ink gradients",
        "photo, 3d render, exaggerated perspective, greasy highlights",
    ),
    "guochao": (
        "guochao illustration, traditional patterns with modern graphic design, red and gold palette, symmetrical composition",
        "outdated, blurry, lowres, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "ukiyoe": (
        "ukiyo-e woodblock print, flat color blocks, clear outlines, traditional Japanese composition",
        "photo, 3d, modern elements, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "photoreal": (
        "hyperrealistic photography, natural lighting, high detail, 35mm lens, natural depth of field",
        "illustration, cartoon, plastic skin, over-smoothed, deformed",
    ),
    "portrait": (
        "realistic portrait photography, soft lighting, shallow depth of field, natural skin texture, natural expression",
        "deformed face, extra fingers, plastic face, oil painting",
    ),
    "food": (
        "food photography, warm light, shallow depth of field, appetizing texture, elegant plating",
        "raw meat, messy background, plastic look",
    ),
    "product": (
        "commercial product photography, clean background, soft reflections, premium material, studio lighting",
        "cluttered background, overexposed, deformed, lowres, blurry, extra limbs, watermark, signature, garbled text",
    ),
    "oil": (
        "classical oil painting, thick brushstrokes, rich color layers, visible canvas texture",
        "flat colors, pixelated, photo",
    ),
    "watercolor": (
        "watercolor painting, transparent glazing, wet-on-wet washes, natural water marks, paper texture",
        "thick oil paint, 3d render, plastic highlights",
    ),
    "sketch": (
        "pencil sketch, black and white line art, fine hatching, paper grain",
        "color, 3d render, photo, rough lines",
    ),
    "children": (
        "children's picture book style, naive warm hand-drawn strokes, bright soft colors, simple cute shapes",
        "horror, realistic, complex dark",
    ),
    "cyberpunk": (
        "cyberpunk style, neon lights, rainy night city, high contrast colors, futuristic tech",
        "pastoral, flat bright, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "vaporwave": (
        "vaporwave aesthetic, pink purple gradients, retro computer UI, grid horizon, dreamy glow",
        "photorealistic, natural landscape",
    ),
    "neon": (
        "neon tube art, glowing lines, dark background, strong color contrast, soft glow",
        "daylight, blurry, lowres, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "steampunk": (
        "steampunk style, brass gears, vintage machinery, warm yellow tones, weathered metal",
        "modern electronics, minimalism, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "dark": (
        "dark fantasy, dramatic chiaroscuro, mysterious atmosphere, epic composition, warm-cool contrast",
        "bright cartoon, mundane, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "storybook": (
        "children's storybook illustration, warm hand-drawn texture, soft dreamy palette, fairytale mood",
        "horror, photorealistic, sharp lines",
    ),
    "flat": (
        "flat vector illustration, simple geometric shapes, solid colors, modern UI illustration",
        "photorealistic, complex texture, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "minimal": (
        "minimalist design, generous negative space, single subject, soft gradient background, restrained palette",
        "cluttered, too many elements, complex texture",
    ),
    "poster": (
        "graphic poster design, strong focal subject, bold negative space, modern layout, headline typography",
        "messy layout, typos, blurry, lowres, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "infographic": (
        "infographic design, clear sections, icons and data visualization, clean typography, clear reading flow",
        "garbled text, crowded layout, illegible",
    ),
    "logo": (
        "logo design, minimal symbol, vector style, single subject, solid background, no text",
        "text, complex background, photo, multiple subjects",
    ),
    "emoji": (
        "sticker emoji style, exaggerated expression, clean outline, white background, cute and funny",
        "complex background, photorealistic, blurry",
    ),
    "render3d": (
        "3d render, C4D style, soft ambient light, subsurface scattering, refined materials and bevels",
        "hand-drawn lines, flat colors, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "clay": (
        "clay figurine, polymer clay material, macro photography, cute 3d form, soft studio light",
        "flat illustration, photorealistic, sharp edges",
    ),
    "wallpaper": (
        "epic landscape wallpaper, cinematic composition, atmospheric lighting, ultra wide, high detail",
        "cluttered foreground, blurry, lowres, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "concept": (
        "concept art, character and environment design, detailed structure, atmospheric lighting, art book layout",
        "low detail, bad proportions, lowres, blurry, deformed, extra limbs, watermark, signature, garbled text",
    ),
    "game": (
        "game environment concept art, epic composition, volumetric light, rich environmental detail, cinematic mood",
        "low poly, mobile game cartoon, blurry",
    ),
}


def resolve_model_preset(model: str) -> ModelPromptPreset | None:
    """按模型名匹配提示词预设（大小写不敏感）。"""
    lowered = str(model or "").strip().lower()
    if not lowered:
        return None
    for preset in _BUILTIN_PRESETS:
        if any(pattern in lowered for pattern in preset.patterns):
            return preset
    return None


def english_style(style) -> tuple[str, str]:
    """取风格的英文正/负面模板；自定义中文风格尽量回退到英文名称/ID。"""
    prefix, negative = STYLE_EN.get(getattr(style, "id", ""), ("", ""))
    if prefix:
        return prefix, negative
    candidates = (getattr(style, "name", ""), getattr(style, "id", ""))
    for value in candidates:
        text = str(value or "").strip()
        if text and all(ord(ch) < 128 for ch in text):
            return f"{text} style", ""
    return "", ""


def is_ascii_prompt(text: str) -> bool:
    return all(ord(ch) < 128 for ch in str(text or ""))
