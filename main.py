# -*- coding: utf-8 -*-
"""AstrBot 插件：绘影生图（多风格 AI 生图）。

用户在 QQ 等平台发一句话即可出图：
    /画 一只戴墨镜的橘猫
    /画 国风水墨 山间小筑
    /画 赛博朋克 雨夜街景 --比例 16:9 --n 2
    （也支持“画一张……”“帮我画……”开头直接触发）

稳定性设计：
- 全局并发闸门 + 排队上限 + 冷却 + 每日额度，防止被打爆或刷额度；
- 单次请求超时、可重试错误退避重试、备用服务商自动降级；
- 图片字节魔数校验，拒绝把错误页当图片发出；
- 本地图片按“超期 + 超量”自动清理，避免撑满磁盘；
- 配置缺失/写错时给出明确指引，不抛异常刷屏。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from astrbot.api import AstrBotConfig, llm_tool, logger
from astrbot.api.event import MessageChain, filter, AstrMessageEvent
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

# 插件页面后端：不同 AstrBot 版本有的提供 astrbot.api.web，有的只有 Quart
try:
    from astrbot.api.web import request as _web_request
except Exception:  # noqa: BLE001 - 旧版本没有该模块
    _web_request = None

try:
    from astrbot.api.web import file_response as _web_file_response
except Exception:  # noqa: BLE001
    _web_file_response = None

try:  # 作为包加载（正常安装方式）
    from .core.breaker import ProviderBreaker
    from .core.config import (
        DEFAULT_BASE_URLS,
        DEFAULT_MODELS,
        PROVIDER_KINDS,
        RuntimeSettings,
        as_bool,
        as_int,
        as_str,
    )
    from .core.catalog import CatalogError, ProviderCatalog
    from .core.limits import LimitError, UsageLimiter
    from .core.model_presets import is_ascii_prompt, resolve_model_preset
    from .core.prompt import (
        build_prompt,
        join_parts,
        sanitize,
        strip_command,
        strip_prefixes,
        truncate,
    )
    from .core.providers import ProviderError, build_chain
    from .core.providers.base import (
        ImageResult,
        ReferenceImage,
        decode_base64,
        download_image,
        sniff_image,
    )
    from .core.sizes import RATIOS, parse_ratio
    from .core.store import ImageStore
    from .core.styles import BUILTIN_STYLES, Style, StyleBook
except ImportError:  # 作为顶层模块加载（测试/独立运行）
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from core.breaker import ProviderBreaker  # type: ignore
    from core.config import (  # type: ignore
        DEFAULT_BASE_URLS,
        DEFAULT_MODELS,
        PROVIDER_KINDS,
        RuntimeSettings,
        as_bool,
        as_int,
        as_str,
    )
    from core.catalog import CatalogError, ProviderCatalog  # type: ignore
    from core.limits import LimitError, UsageLimiter  # type: ignore
    from core.model_presets import is_ascii_prompt, resolve_model_preset  # type: ignore
    from core.prompt import (  # type: ignore
        build_prompt,
        join_parts,
        sanitize,
        strip_command,
        strip_prefixes,
        truncate,
    )
    from core.providers import ProviderError, build_chain  # type: ignore
    from core.providers.base import (  # type: ignore
        ImageResult,
        ReferenceImage,
        decode_base64,
        download_image,
        sniff_image,
    )
    from core.sizes import RATIOS, parse_ratio  # type: ignore
    from core.store import ImageStore  # type: ignore
    from core.styles import BUILTIN_STYLES, Style, StyleBook  # type: ignore

PLUGIN_NAME = "astrbot_plugin_imggen"
PLUGIN_VERSION = "2.3.0"
COMMAND_NAMES = ("画", "绘画", "画图", "生图", "draw", "imagine", "绘制")
STYLE_COMMAND_NAMES = ("画风", "风格", "画风列表")
STATUS_COMMAND_NAMES = ("画状态", "生图状态", "绘图状态")
PROVIDER_COMMAND_NAMES = ("画服务商", "生图服务商", "画线路", "切换服务商")
MODEL_COMMAND_NAMES = ("画模型", "生图模型", "切换模型", "画模型列表")

# 页面下载/缩略图只允许访问形如 2026-11-18/img_xxx.png 的文件
_SAFE_IMAGE_NAME = re.compile(
    r"^\d{4}-\d{2}-\d{2}/[\w.\-]+\.(?:png|jpe?g|webp|gif)$", re.IGNORECASE
)
_MIME_BY_SUFFIX = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

USAGE = (
    "🎨 生图用法：\n"
    "/画 <描述>                如：/画 一只戴墨镜的橘猫\n"
    "/画 <风格> <描述>         如：/画 国风水墨 山间小筑\n"
    "/画 赛博朋克 雨夜街景 --比例 16:9 --n 2\n"
    "/画风 看全部风格 · /画状态 看配额 · /画清理 清理旧图\n"
    "/画任务 看后台任务 · /画取消 <编号|全部> 取消任务\n"
    "/画服务商 查看提供商 · /画模型 看全部模型 · /画模型 <编号|模型名> 切换自己的模型"
)

# ---------- 工作台「设置」可编辑项 ----------

_PROVIDER_LABELS = {
    "openai": "OpenAI 兼容（OpenAI / 中转站）",
    "gemini": "Google Gemini",
    "dashscope": "阿里云百炼 DashScope",
    "mock": "离线占位图（mock）",
}
_PROVIDER_MODELS: dict[str, tuple[str, ...]] = {
    "openai": (
        "gpt-image-1",
        "dall-e-3",
        "dall-e-2",
        "flux.1-schnell",
        "flux.1-dev",
        "cogview-4",
        "qwen-image",
    ),
    "gemini": (
        "gemini-2.5-flash-image",
        "gemini-2.0-flash-preview-image-generation",
    ),
    "dashscope": (
        "qwen-image-plus",
        "qwen-image",
        "wanx2.1-t2i-turbo",
        "wanx2.1-t2i-plus",
    ),
    "mock": ("mock-1",),
}
_QUALITY_OPTIONS = ("auto", "high", "medium", "low", "standard", "hd")
_RESPONSE_FORMATS = ("auto", "url", "b64")

# 图生图参考图：上限与允许格式（OpenAI 兼容 edits 支持 png/jpeg/webp）
_MAX_REFERENCE_BYTES = 10 * 1024 * 1024
_ALLOWED_REFERENCE_MIMES = {"image/png", "image/jpeg", "image/webp"}
_DEFAULT_EDIT_PROMPT = (
    "在保持原图主体与构图的前提下，重新绘制并提升细节、光影与整体质感"
)


def _mask_secret(value: str) -> str:
    """密钥只展示掩码；空值返回空串。"""
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:3]}****{text[-4:]}"


def _config_value(mapping, key: str, default=None):
    """容错读取配置对象（AstrBotConfig 可能是 dict 或自定义映射）。"""
    try:
        value = mapping.get(key, default)
    except Exception:  # noqa: BLE001
        return default
    return default if value is None else value


HELP_TEXT = USAGE + "\n\n也可以在聊天里直接说“画一张……”“帮我画……”来触发。"

_HELP_WORDS = {"help", "帮助", "?", "？", "画帮助", "用法"}

# 参数解析（支持 --n 2 / --比例 16:9 / --风格 国风 与 比例:16:9 两种写法）
_NUM_FLAG = re.compile(r"--(?:n|num|数量)\s*[=:：]?\s*(\d+)", re.I)
_RATIO_FLAG = re.compile(
    r"--(?:ratio|size|比例|尺寸)\s*[=:：]?\s*([0-9a-zA-Z:：x×*]+)", re.I
)
_STYLE_FLAG = re.compile(r"--(?:style|风格)\s*[=:：]?\s*([^\s，,]+)", re.I)
_INLINE_STYLE = re.compile(r"(?:风格|画风)\s*[=:：]\s*([^\s，,]+)")
_INLINE_RATIO = re.compile(r"(?:比例|尺寸)\s*[=:：]\s*([0-9a-zA-Z:：x×*]+)")
_NEG_FLAG = re.compile(
    r"--(?:negative|neg|负面|负面提示词|avoid|不要)\s*(?:[=:：]\s*|\s+)"
    r"(?:\"([^\"]+)\"|'([^']+)'|(.+?))"
    r"(?=\s+--[A-Za-z一-鿿]+|$)",
    re.I,
)
_NEG_LABEL = re.compile(
    r"(?:^|\s)(?:负面|负向|negative)\s*[:：]\s*(.+?)"
    r"(?=\s+(?:正面|positive)\s*[:：]|$)",
    re.I,
)
_POS_LABEL = re.compile(r"(?:^|\s)(?:正面|positive)\s*[:：]\s*", re.I)


@dataclass
class RequestSpec:
    prompt: str = ""
    negative: str = ""
    style: Style | None = None
    ratio: str = "1:1"
    count: int = 1
    error: str = ""  # 非空则直接回复该文本并结束
    notice: str = ""  # 需要随结果一起提示的说明


def _extract(pattern: re.Pattern, text: str) -> tuple[str | None, str]:
    match = pattern.search(text)
    if not match:
        return None, text
    return match.group(1), (text[: match.start()] + " " + text[match.end() :])


class ImageGenPlugin(Star):
    """绘影生图插件主类。"""

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.context = context
        self.config = config
        self.settings = RuntimeSettings.from_mapping(config)

        self._styles: StyleBook | None = None
        self._store: ImageStore | None = None
        self._limiter: UsageLimiter | None = None
        self._breaker = ProviderBreaker(threshold=3, cooldown=120.0)
        self._chain: list = []
        self._catalog_obj: ProviderCatalog | None = None
        self._http: object | None = None
        self._data_dir_path: Path | None = None
        self._last_cleanup = 0.0
        self._bg_tasks: set[asyncio.Task] = set()
        self._tool_queue: asyncio.Queue | None = None
        self._tool_workers: list[asyncio.Task] = []
        self._tool_jobs: dict[str, dict] = {}
        self._stopping = False
        self._worker_restart_at = 0.0
        self._worker_restarts = 0

        if not self.settings.primary_ready():
            logger.warning(
                "[imggen] 生图服务尚未配置完成：请在 WebUI 插件配置中填写 "
                "provider / api_key / model（或把 provider 设为 mock 先试用）"
            )

        self._register_web_apis(context)

    # ==================================================================
    # 初始化
    # ==================================================================

    def _data_dir(self) -> Path:
        if self._data_dir_path is None:
            path: Path | None = None
            try:
                from astrbot.api.star import StarTools

                path = Path(str(StarTools.get_data_dir(PLUGIN_NAME)))
            except Exception:  # noqa: BLE001 - 非 AstrBot 环境或旧版 API
                path = None
            if path is None:
                path = Path(__file__).resolve().parent / "data"
            try:
                path.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                logger.error(f"[imggen] 数据目录创建失败，改用插件目录：{exc!r}")
                path = Path(__file__).resolve().parent / "data"
                path.mkdir(parents=True, exist_ok=True)
            self._data_dir_path = path
        return self._data_dir_path

    def _catalog(self) -> ProviderCatalog:
        if self._catalog_obj is None:
            seed = RuntimeSettings.from_mapping(self.config).primary
            self._catalog_obj = ProviderCatalog(
                self._data_dir() / "providers.json", seed
            )
        return self._catalog_obj

    def _refresh_effective_settings(self) -> RuntimeSettings:
        """把模型目录的全局当前模型叠加到插件配置上。"""
        base = RuntimeSettings.from_mapping(self.config)
        try:
            catalog = self._catalog()
            resolved = catalog.resolve(catalog.active_uid)
            primary = resolved[0] if resolved is not None else base.primary
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 读取模型目录失败，回退插件配置：{exc!r}")
            primary = base.primary
        self.settings = replace(base, primary=primary)
        return self.settings

    def _effective_for_user(
        self, user_key: str
    ) -> tuple[RuntimeSettings, list, dict | None]:
        """按用户偏好解析当前模型；返回 (settings, chain, model_info)。"""
        try:
            catalog = self._catalog()
            uid = catalog.user_uid(user_key)
            resolved = catalog.resolve(uid)
            if resolved is None:
                return self.settings, self._chain, None
            profile, info = resolved
            if uid == catalog.active_uid:
                return self.settings, self._chain, info
            settings = replace(self.settings, primary=profile)
            return settings, build_chain(settings), info
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 解析用户模型失败，使用全局模型：{exc!r}")
            return self.settings, self._chain, None

    def _ensure(self) -> None:
        """懒加载风格库/存储/限流器/服务商链。"""
        if self._styles is not None:
            self._ensure_tool_workers()
            return
        data_dir = self._data_dir()
        self._refresh_effective_settings()
        self._styles = StyleBook(data_dir / "styles.json")
        for note in self._styles.load_notes:
            logger.info(f"[imggen] 用户风格：{note}")
        self._store = ImageStore(
            data_dir / "images",
            keep_days=self.settings.keep_days,
            max_files=self.settings.max_files,
        )
        self._limiter = UsageLimiter(
            cooldown_seconds=self.settings.cooldown_seconds,
            daily_limit=self.settings.daily_limit,
            max_concurrency=self.settings.max_concurrency,
            queue_timeout=self.settings.queue_timeout,
            max_queue=self.settings.max_queue,
            state_path=data_dir / "usage.json",
        )
        self._chain = build_chain(self.settings)
        if not self._chain:
            logger.warning(
                "[imggen] 没有可用的生图服务商（配置不完整），/画 将返回配置指引"
            )
        try:
            self._ensure_tool_workers()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 工具后台 worker 启动失败：{exc!r}")

    async def _http_session(self):
        if self._http is None or getattr(self._http, "closed", True):
            try:
                import aiohttp
            except ImportError as exc:  # pragma: no cover - AstrBot 自带
                raise ProviderError(
                    f"缺少 aiohttp 依赖：{exc}", retryable=False
                ) from None
            self._http = aiohttp.ClientSession()
        return self._http

    # ==================================================================
    # 上下文判断
    # ==================================================================

    @staticmethod
    def _is_admin(event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_admin())
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _is_group(event: AstrMessageEvent) -> bool:
        try:
            return bool(event.get_group_id())
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _user_key(event: AstrMessageEvent) -> str:
        platform = ""
        try:
            platform = str(event.get_platform_name() or "")
        except Exception:  # noqa: BLE001
            platform = ""
        sender = ""
        try:
            sender = str(event.get_sender_id() or "")
        except Exception:  # noqa: BLE001
            sender = ""
        if not sender:
            try:
                sender = str(event.get_session_id() or "")
            except Exception:  # noqa: BLE001
                sender = str(getattr(event, "unified_msg_origin", "") or "anonymous")
        return f"{platform}:{sender}"

    @staticmethod
    def _message_text(event: AstrMessageEvent) -> str:
        try:
            return str(event.message_str or "")
        except Exception:  # noqa: BLE001
            return ""

    def _precheck(self, event: AstrMessageEvent) -> str:
        settings = self.settings
        if settings.admin_only and not self._is_admin(event):
            return "🔒 生图功能当前仅管理员可用。"
        is_group = self._is_group(event)
        if is_group and not settings.allow_group:
            return "🚫 生图功能暂未开放群聊使用。"
        if not is_group and not settings.allow_private:
            return "🚫 生图功能暂未开放私聊使用。"
        return ""

    @staticmethod
    def _claim(event: AstrMessageEvent) -> bool:
        """同一事件只处理一次，避免命令与关键词触发重复出图。"""
        try:
            if getattr(event, "_imggen_claimed", False):
                return False
            setattr(event, "_imggen_claimed", True)
        except Exception:  # noqa: BLE001 - 部分平台事件禁用属性写入
            return True
        return True

    def _check_prompt(self, prompt: str) -> str:
        lowered = prompt.lower()
        for word in self.settings.blocked_words:
            if word and word.lower() in lowered:
                return "🚫 提示词包含被禁止的内容，请换个描述。"
        return ""

    # ==================================================================
    # 请求解析
    # ==================================================================

    def _stylebook(self) -> StyleBook:
        self._ensure()
        assert self._styles is not None
        return self._styles

    # ---------- 自定义风格管理 ----------

    def _styles_raw_path(self) -> Path:
        return self._data_dir() / "styles.json"

    def _load_styles_raw(self) -> dict:
        path = self._styles_raw_path()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = {}
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 读取 styles.json 失败：{exc!r}")
            raw = {}
        data = raw if isinstance(raw, dict) else {}
        styles = data.get("styles")
        if not isinstance(styles, dict):
            styles = {
                k: v
                for k, v in data.items()
                if k not in ("styles", "override", "disable") and isinstance(v, dict)
            }
        override = data.get("override")
        if not isinstance(override, dict):
            override = {}
        disable = data.get("disable")
        if not isinstance(disable, list):
            disable = []
        return {
            "styles": {str(k): v for k, v in styles.items() if isinstance(v, dict)},
            "override": {str(k): v for k, v in override.items() if isinstance(v, dict)},
            "disable": [str(x) for x in disable if isinstance(x, str)],
        }

    def _save_styles_raw(self, data: dict) -> None:
        path = self._styles_raw_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def _style_to_dict(style: Style) -> dict:
        return {
            "id": style.id,
            "name": style.name,
            "category": style.category,
            "summary": style.summary,
            "prefix": style.prefix,
            "suffix": style.suffix,
            "negative": style.negative,
            "ratio": style.ratio,
            "aliases": list(style.aliases),
        }

    def _style_admin_rows(self) -> list[dict]:
        self._ensure()
        raw = self._load_styles_raw()
        disable = set(raw["disable"])
        effective = self._styles.styles if self._styles else {}
        rows: list[dict] = []
        for base in BUILTIN_STYLES:
            style = effective.get(base.id) or base
            if style is base:
                patch = raw["override"].get(base.id)
                if isinstance(patch, dict):
                    allowed = {
                        k: v
                        for k, v in patch.items()
                        if k in Style.__dataclass_fields__
                    }
                    try:
                        style = replace(base, **allowed)
                    except Exception:  # noqa: BLE001
                        style = base
            row = self._style_to_dict(style)
            row.update(
                {
                    "builtin": True,
                    "enabled": base.id not in disable,
                    "overridden": base.id in raw["override"],
                }
            )
            rows.append(row)
        for style_id, item in raw["styles"].items():
            if any(row["id"] == style_id for row in rows):
                continue
            style = effective.get(style_id) or StyleBook._build_style(style_id, item)
            if style is None:
                continue
            row = self._style_to_dict(style)
            row.update(
                {
                    "builtin": False,
                    "enabled": style_id not in disable,
                    "overridden": False,
                }
            )
            rows.append(row)
        return rows

    def _parse_style_payload(self, payload: dict) -> tuple[str, dict]:
        style_id = as_str(payload.get("id")).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_\-]{0,31}", style_id):
            raise ValueError(
                "风格 id 只能用小写字母、数字、下划线和连字符（最长 32 位）"
            )
        name = as_str(payload.get("name"))[:80]
        if not name:
            raise ValueError("风格名称不能为空")
        aliases_raw = payload.get("aliases")
        if isinstance(aliases_raw, (list, tuple)):
            aliases = [as_str(x) for x in aliases_raw if as_str(x)]
        else:
            aliases = [
                x.strip()
                for x in re.split(r"[,，]", str(aliases_raw or ""))
                if x.strip()
            ]
        fields = {
            "name": name,
            "category": as_str(payload.get("category"))[:40] or "自定义",
            "summary": as_str(payload.get("summary"))[:120] or "用户自定义风格",
            "prefix": as_str(payload.get("prefix"))[:600],
            "suffix": as_str(payload.get("suffix"))[:300],
            "negative": as_str(payload.get("negative"))[:300],
            "ratio": as_str(payload.get("ratio"))[:20],
            "aliases": aliases[:20],
        }
        return style_id, fields

    @staticmethod
    def _extract_negative(text: str) -> tuple[str, str]:
        """从命令文本中拆出独立负面提示词（--负面 / 负面：...）。"""
        raw = str(text or "")
        negative_parts: list[str] = []
        match = _NEG_FLAG.search(raw)
        if match:
            value = match.group(1) or match.group(2) or match.group(3) or ""
            if value.strip():
                negative_parts.append(value.strip())
            raw = raw[: match.start()] + " " + raw[match.end() :]
        match = _NEG_LABEL.search(raw)
        if match:
            value = match.group(1).strip()
            if value:
                negative_parts.append(value)
            raw = raw[: match.start()] + " " + raw[match.end() :]
        raw = _POS_LABEL.sub("", raw, count=1)
        return raw.strip(), ", ".join(negative_parts).strip()

    def _parse_request(self, text: str) -> RequestSpec:
        book = self._stylebook()
        settings = self.settings
        raw, negative_raw = self._extract_negative(text)
        raw = raw.strip()
        if not raw:
            return RequestSpec(error=USAGE)
        if raw.lower() in _HELP_WORDS:
            return RequestSpec(error=HELP_TEXT)

        style_name = ""
        count: int | None = None
        ratio_raw = ""
        notice = ""

        value, raw = _extract(_NUM_FLAG, raw)
        if value:
            try:
                count = int(value)
            except ValueError:
                count = None
        value, raw = _extract(_STYLE_FLAG, raw)
        if value:
            style_name = value
        value, raw = _extract(_RATIO_FLAG, raw)
        if value:
            ratio_raw = value

        if not style_name:
            value, raw = _extract(_INLINE_STYLE, raw)
            if value:
                style_name = value
        if not ratio_raw:
            value, raw = _extract(_INLINE_RATIO, raw)
            if value:
                ratio_raw = value

        # 首个词是风格名时视为显式指定风格（整词匹配，避免误吞句子）
        trimmed = raw.strip()
        tokens = trimmed.split()
        if tokens and not style_name:
            candidate = tokens[0].strip("，,。.！!？?：:")
            found = book.resolve_token(candidate)
            if found is not None:
                style_name = candidate
                trimmed = trimmed[len(tokens[0]) :]

        prompt = sanitize(" ".join(trimmed.split()), settings.max_prompt_chars)
        if not prompt:
            return RequestSpec(error=USAGE)

        style: Style | None = None
        if style_name:
            style = book.resolve(style_name)
            if style is None:
                notice = f"未找到风格「{style_name}」，已按自动风格处理。"
        if style is None:
            style = book.detect(prompt)
        if style is None:
            style = book.get(settings.default_style)

        ratio = parse_ratio(
            ratio_raw or style.ratio or settings.default_ratio, settings.default_ratio
        )
        return RequestSpec(
            prompt=prompt,
            negative=sanitize(negative_raw, 300),
            style=style,
            ratio=ratio,
            count=settings.allowed_images(count),
            notice=notice,
        )

    # ==================================================================
    # 生成
    # ==================================================================

    def _config_hint(self) -> str:
        return (
            "⚠️ 还没有可用的生图服务。请到 AstrBot WebUI → 插件 → 绘影生图 中填写：\n"
            "provider（openai / gemini / dashscope）、api_key、model；base_url 可留空用默认。\n"
            "想先体验可把 provider 设为 mock（离线占位图，不联网）。"
        )

    # ---------- 图生图参考图 ----------

    @staticmethod
    def _reference_name(mime: str) -> str:
        ext = {"image/jpeg": "jpg", "image/webp": "webp"}.get(mime, "png")
        return f"reference.{ext}"

    @classmethod
    def _validate_reference(cls, data: bytes) -> tuple[bytes, str] | None:
        if not data or len(data) > _MAX_REFERENCE_BYTES:
            return None
        detected = sniff_image(data)
        if not detected:
            return None
        _ext, mime = detected
        if mime not in _ALLOWED_REFERENCE_MIMES:
            return None
        return data, mime

    async def _load_reference_source(self, value: str) -> ReferenceImage:
        """把 QQ 图片组件里的路径 / URL / base64 读成参考图。"""
        text = str(value or "").strip()
        if not text:
            raise ProviderError("参考图地址为空", retryable=False)
        if text.startswith("base64://"):
            text = "data:image/png;base64," + text[len("base64://") :]
        if text.startswith("data:"):
            try:
                data = decode_base64(text)
            except ProviderError as exc:
                raise ProviderError(
                    f"参考图解码失败：{exc.message}", retryable=False
                ) from None
            return self._make_reference(data)

        path_text = text[7:] if text.startswith("file://") else text
        if path_text.lower().startswith(("http://", "https://")):
            try:
                session = await self._http_session()
                data = await download_image(
                    session,
                    path_text,
                    max_bytes=_MAX_REFERENCE_BYTES,
                    timeout=self.settings.request_timeout,
                    secret=self.settings.primary.api_key,
                )
            except ProviderError as exc:
                raise ProviderError(
                    f"参考图下载失败：{exc.message}", retryable=False
                ) from None
            return self._make_reference(data)

        try:
            raw_path = Path(path_text)
        except (OSError, ValueError):
            raise ProviderError("参考图路径无效", retryable=False) from None
        candidates = (
            [raw_path]
            if raw_path.is_absolute()
            else [Path.cwd() / raw_path, self._data_dir() / raw_path]
        )
        for candidate in candidates:
            try:
                if not candidate.is_file():
                    continue
                if candidate.stat().st_size > _MAX_REFERENCE_BYTES:
                    raise ProviderError("参考图过大（最大 10MB）", retryable=False)
                data = await asyncio.to_thread(candidate.read_bytes)
            except OSError:
                continue
            return self._make_reference(data)
        raise ProviderError("参考图读取失败：文件不存在或无法访问", retryable=False)

    def _make_reference(self, data: bytes) -> ReferenceImage:
        checked = self._validate_reference(data)
        if checked is None:
            raise ProviderError(
                "参考图格式不支持：请发送 PNG / JPEG / WebP，且不超过 10MB",
                retryable=False,
            )
        data, mime = checked
        return ReferenceImage(data=data, mime=mime, name=self._reference_name(mime))

    def _parse_reference_payload(self, value: str) -> ReferenceImage:
        """解析工作台上传的 data URI / base64 参考图。"""
        text = str(value or "").strip()
        if not text:
            raise ProviderError("参考图为空", retryable=False)
        if text.startswith("base64://"):
            text = "data:image/png;base64," + text[len("base64://") :]
        if not text.startswith("data:"):
            text = "data:image/png;base64," + text
        if len(text) > _MAX_REFERENCE_BYTES * 2:
            raise ProviderError("参考图过大（最大 10MB）", retryable=False)
        try:
            data = decode_base64(text)
        except ProviderError as exc:
            raise ProviderError(
                f"参考图解码失败：{exc.message}", retryable=False
            ) from None
        return self._make_reference(data)

    @staticmethod
    def _image_component_value(comp) -> str:
        if comp is None:
            return ""
        if not isinstance(comp, Image) and comp.__class__.__name__ != "Image":
            return ""
        for attr in ("path", "file", "url"):
            value = getattr(comp, attr, "") or ""
            if value:
                return str(value)
        return ""

    async def _extract_reference_image(
        self, event: AstrMessageEvent
    ) -> ReferenceImage | None:
        """取当前消息的第一张图片；没有则取被引用/回复消息里的图片。"""
        try:
            message = getattr(getattr(event, "message_obj", None), "message", None)
        except Exception:  # noqa: BLE001
            message = None
        if message is None or isinstance(message, (str, bytes)):
            return None
        try:
            components = list(message)
        except TypeError:
            return None

        for comp in components:
            value = self._image_component_value(comp)
            if value:
                return await self._load_reference_source(value)

        # QQ 引用/回复某张图片：AstrBot 会把被引用消息解析到 Reply.chain
        for comp in components:
            if comp is None:
                continue
            if comp.__class__.__name__ != "Reply" and not hasattr(comp, "chain"):
                continue
            try:
                chain = list(getattr(comp, "chain", None) or [])
            except TypeError:
                continue
            for sub in chain:
                value = self._image_component_value(sub)
                if value:
                    logger.info("[imggen] 从引用消息中读取到参考图")
                    return await self._load_reference_source(value)
        return None

    @staticmethod
    def _provider_key(provider) -> str:
        return "|".join(
            (
                str(getattr(provider, "kind", "")),
                str(getattr(provider, "base_url", "")),
                str(getattr(provider, "model", "")),
            )
        )

    @staticmethod
    def _should_trip_breaker(exc: ProviderError) -> bool:
        """超时虽然不重试（防重复计费），但仍应计入熔断。"""
        if exc.retryable:
            return True
        if exc.status is not None and (exc.status == 429 or exc.status >= 500):
            return True
        return "超时" in (exc.message or "")

    async def _create_images(
        self,
        prompt: str,
        negative: str,
        count: int,
        ratio: str,
        *,
        reference: ReferenceImage | None = None,
        settings: RuntimeSettings | None = None,
        chain: list | None = None,
    ) -> list[ImageResult]:
        self._ensure()
        settings = settings or self.settings
        chain = self._chain if chain is None else chain
        if not chain:
            raise ProviderError(self._config_hint(), retryable=False)

        session = await self._http_session()
        errors: list[tuple[str, ProviderError]] = []
        for provider in chain:
            if reference is not None and not getattr(provider, "supports_edit", False):
                errors.append(
                    (
                        provider.kind,
                        ProviderError(
                            "当前服务商不支持图生图（仅 OpenAI 兼容 / mock）",
                            retryable=False,
                        ),
                    )
                )
                if not settings.fallback_on_error:
                    break
                continue
            key = self._provider_key(provider)
            if not self._breaker.allow(key):
                wait = int(self._breaker.retry_after(key)) + 1
                errors.append(
                    (
                        provider.kind,
                        ProviderError(
                            f"该服务商连续失败，已熔断约 {wait} 秒", retryable=False
                        ),
                    )
                )
                if not settings.fallback_on_error:
                    break
                continue
            try:
                if reference is not None:
                    results = await provider.edit(
                        session,
                        prompt=prompt,
                        negative=negative,
                        n=count,
                        ratio=ratio,
                        image=reference,
                    )
                else:
                    results = await provider.generate(
                        session, prompt=prompt, negative=negative, n=count, ratio=ratio
                    )
                if results:
                    self._breaker.record_success(key)
                    return results
                errors.append((provider.kind, ProviderError("返回了空结果")))
            except ProviderError as exc:
                if self._should_trip_breaker(exc):
                    self._breaker.record_failure(key)
                logger.warning(
                    f"[imggen] 服务商 {provider.kind} 生成失败：{exc.message}"
                )
                errors.append((provider.kind, exc))
                if not settings.fallback_on_error:
                    break
            except Exception as exc:  # noqa: BLE001 - 适配器不应抛出其它异常
                self._breaker.record_failure(key)
                logger.error(f"[imggen] 服务商 {provider.kind} 异常：{exc!r}")
                errors.append(
                    (
                        provider.kind,
                        ProviderError(f"内部错误：{exc.__class__.__name__}"),
                    )
                )
                if not settings.fallback_on_error:
                    break

        if not errors:
            raise ProviderError("生成失败（无可用服务商）", retryable=False)
        tried = " / ".join(kind for kind, _ in errors)
        last = errors[-1][1]
        raise ProviderError(
            f"{last.message}（已尝试：{tried}）",
            retryable=last.retryable,
            status=last.status,
        )

    async def _send_text(self, umo: str, text: str) -> bool:
        """按会话主动发送纯文本（工具后台任务用）。"""
        if not umo or not text:
            return False
        try:
            try:
                chain = MessageChain().message(text)
            except Exception:  # noqa: BLE001 - 老版本退回列表构造
                chain = MessageChain([Plain(text)])
            ok = await asyncio.wait_for(
                self.context.send_message(umo, chain), timeout=20
            )
            if not ok:
                logger.warning(f"[imggen] 主动发送文本返回 False：{umo}")
            return bool(ok)
        except asyncio.TimeoutError:
            logger.warning("[imggen] 主动发送文本超时（20s）")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 主动发送文本失败：{exc!r}")
            return False

    async def _send_tool_result(
        self, umo: str, paths: list[Path], style: Style, elapsed: float
    ) -> bool:
        """工具后台完成后的图文回包：说明文字 + 图片。"""
        caption = f"🎨 绘制完成 · {style.name} · {elapsed:.1f}s"
        if len(paths) > 1:
            caption += f" · {len(paths)} 张"
        try:
            try:
                chain = MessageChain().message(caption)
                for path in paths:
                    chain.file_image(str(path))
            except Exception:  # noqa: BLE001
                chain = MessageChain(
                    [Plain(caption)]
                    + [Image.fromFileSystem(str(path)) for path in paths]
                )
            ok = await asyncio.wait_for(
                self.context.send_message(umo, chain), timeout=30
            )
            if not ok:
                logger.warning(f"[imggen] 主动发送结果返回 False：{umo}")
            return bool(ok)
        except asyncio.TimeoutError:
            logger.warning("[imggen] 主动发送结果超时（30s）")
            return False
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 主动发送结果失败：{exc!r}")
            return False

    # ---------- 工具后台 worker 池 ----------

    def _ensure_tool_workers(self) -> asyncio.Queue:
        """启动/补齐常驻 worker 池（大小 = max_concurrency）。"""
        if self._tool_queue is None:
            self._tool_queue = asyncio.Queue()
        if self._stopping:
            return self._tool_queue
        try:
            size = max(1, int(self.settings.max_concurrency))
        except Exception:  # noqa: BLE001
            size = 1
        self._tool_workers = [task for task in self._tool_workers if not task.done()]
        for _ in range(max(0, size - len(self._tool_workers))):
            task = asyncio.create_task(self._tool_worker_loop())
            task.add_done_callback(self._on_tool_worker_done)
            self._tool_workers.append(task)
        return self._tool_queue

    def _on_tool_worker_done(self, task: asyncio.Task) -> None:
        self._tool_workers = [
            item for item in self._tool_workers if item is not task and not item.done()
        ]
        if self._stopping:
            return
        if task.cancelled():
            logger.warning("[imggen] 工具后台 worker 意外被取消")
        else:
            exc = task.exception()
            if exc is not None:
                logger.error(f"[imggen] 工具后台 worker 退出：{exc!r}")
        now = time.monotonic()
        if now - self._worker_restart_at < 5.0:
            self._worker_restarts += 1
        else:
            self._worker_restarts = 1
        self._worker_restart_at = now
        if self._worker_restarts > 3:
            logger.error("[imggen] 工具后台 worker 反复退出，暂停自动重启")
            return
        try:
            self._ensure_tool_workers()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 工具后台 worker 重启失败：{exc!r}")

    async def _tool_worker_loop(self) -> None:
        queue = self._tool_queue
        if queue is None:
            return
        logger.info("[imggen] 工具后台 worker 启动")
        while True:
            job = await queue.get()
            job_id = str(job.get("job_id") or "")
            record = self._tool_jobs.get(job_id)
            if record is not None and record.get("status") == "cancelled":
                queue.task_done()
                continue
            if record is not None:
                record["status"] = "running"
                record["started_at"] = time.time()
                if record.get("cancel_requested"):
                    record["status"] = "cancelled"
                    record["finished_at"] = time.time()
                    queue.task_done()
                    continue
            task = asyncio.create_task(self._run_tool_generation(**job))
            if record is not None:
                record["task"] = task
            task.add_done_callback(
                lambda done, jid=job_id: self._on_job_task_done(jid, done)
            )
            try:
                # asyncio.wait 不会把“任务被取消”的异常抛给 worker
                await asyncio.wait({task})
            except asyncio.CancelledError:
                queue.task_done()
                raise
            queue.task_done()
            self._worker_restarts = 0

    def _on_job_task_done(self, job_id: str, task: asyncio.Task) -> None:
        record = self._tool_jobs.get(job_id)
        if record is None:
            return
        record["finished_at"] = time.time()
        record["task"] = None
        if task.cancelled():
            record["status"] = "cancelled"
            return
        exc = task.exception()
        if exc is not None:
            record["status"] = "failed"
            record["error"] = record.get("error") or str(exc)
            logger.error(f"[imggen] 工具任务 #{job_id} 异常：{exc!r}")
            return
        try:
            ok = bool(task.result())
        except Exception:  # noqa: BLE001
            ok = False
        record["status"] = "success" if ok else "failed"
        if ok:
            record["error"] = ""

    # ---------- 工具任务登记 ----------

    def _new_job_id(self) -> str:
        while True:
            candidate = secrets.token_hex(3)
            if candidate not in self._tool_jobs:
                return candidate

    def _prune_jobs(self) -> None:
        if len(self._tool_jobs) <= 60:
            return
        finished = sorted(
            (
                (job_id, job)
                for job_id, job in self._tool_jobs.items()
                if job.get("status") in ("success", "failed", "cancelled")
                and not job.get("task")
            ),
            key=lambda item: item[1].get("finished_at") or 0.0,
        )
        for job_id, _job in finished[: max(0, len(self._tool_jobs) - 60)]:
            self._tool_jobs.pop(job_id, None)

    def _visible_jobs(self, event: AstrMessageEvent) -> list[dict]:
        user_key = self._user_key(event)
        admin = self._is_admin(event)
        jobs = [
            job
            for job in self._tool_jobs.values()
            if admin or job.get("user_key") == user_key
        ]
        jobs.sort(key=lambda job: job.get("created_at", 0.0), reverse=True)
        return jobs

    @staticmethod
    def _job_status_text(status: str) -> str:
        return {
            "queued": "排队中",
            "running": "生成中",
            "success": "已完成",
            "failed": "失败",
            "cancelled": "已取消",
        }.get(status, status)

    def _format_job(self, job: dict) -> str:
        age = max(0, int(time.time() - float(job.get("created_at") or time.time())))
        line = (
            f"#{job['id']} {self._job_status_text(job['status'])}"
            f" · {job.get('style') or '-'} · {job.get('count') or 1} 张 · {age}s"
        )
        if job.get("error"):
            line += " · " + truncate(str(job["error"]), 60)
        return line

    async def _tool_heartbeat(
        self, umo: str, started: float, done: asyncio.Event
    ) -> None:
        """长时间生成时每 60 秒告知用户仍在处理。"""
        while True:
            try:
                await asyncio.wait_for(done.wait(), timeout=60)
                return
            except asyncio.TimeoutError:
                elapsed = int(time.monotonic() - started)
                logger.info(f"[imggen] 工具生成仍在进行：{elapsed}s")
                await self._send_text(umo, f"🖌️ 图片仍在生成中（已等待 {elapsed} 秒）…")
            except asyncio.CancelledError:
                raise

    async def _run_tool_generation(
        self,
        *,
        job_id: str = "",
        umo: str,
        user_key: str,
        style: Style,
        text: str,
        ratio: str,
        count: int,
        negative_text: str = "",
    ) -> bool:
        """工具后台生成任务：不受 AstrBot 工具 120s 超时限制，返回是否成功。"""
        record = self._tool_jobs.get(job_id)

        def fail(message: str) -> bool:
            if record is not None:
                record["error"] = message
            return False

        limiter = self._limiter
        if limiter is None:
            message = "❌ 生成失败：插件尚未初始化完成，请稍后重试。"
            await self._send_text(umo, message)
            return fail(message)
        try:
            await limiter.acquire(user_key)
        except LimitError as exc:
            await self._send_text(umo, f"⏳ {exc.message}")
            return fail(exc.message)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 工具限流器异常：{exc!r}")
            message = "❌ 生成失败：限流器异常，请查看 AstrBot 日志。"
            await self._send_text(umo, message)
            return fail(message)

        success = False
        started = time.monotonic()
        logger.info(
            f"[imggen] 工具生成开始：#{job_id} {umo} "
            f"style={style.name} count={count} ratio={ratio}"
        )
        done = asyncio.Event()
        heartbeat = asyncio.create_task(self._tool_heartbeat(umo, started, done))
        try:
            settings, chain, model_info = self._effective_for_user(user_key)
            negative_hint = settings.negative_as_hint and not (
                chain and getattr(chain[0], "supports_negative", False)
            )
            model_name = (model_info or {}).get(
                "model"
            ) or settings.primary.resolved_model()
            prompt_for_generation = await self._enhance_prompt(text, umo)
            prompt_for_generation, preset = await self._prepare_prompt_for_model(
                prompt_for_generation, model_name, umo
            )
            negative_for_generation = await self._prepare_negative_for_model(
                negative_text, umo, preset
            )
            final_prompt, negative = build_prompt(
                style,
                prompt_for_generation,
                negative_as_hint=negative_hint,
                preset=preset,
                extra_negative=negative_for_generation,
            )
            budget = max(
                180.0,
                min(
                    420.0,
                    settings.request_timeout * (max(1, len(chain)) + 1) + 30,
                ),
            )
            try:
                results = await asyncio.wait_for(
                    self._create_images(
                        final_prompt,
                        negative,
                        count,
                        ratio,
                        settings=settings,
                        chain=chain,
                    ),
                    timeout=budget,
                )
            except asyncio.TimeoutError:
                raise ProviderError(
                    f"生成超时（超过 {int(budget)} 秒），请稍后重试或换更快的模型/服务商",
                    retryable=False,
                ) from None
            meta = self._history_meta(
                prompt=text,
                style=style,
                ratio=ratio,
                count=count,
                final_prompt=final_prompt,
                source="tool",
                model_info=model_info,
                negative=negative_text,
            )
            paths = await asyncio.to_thread(self._save_results, results, meta)
            elapsed = time.monotonic() - started
            sent = await self._send_tool_result(umo, paths, style, elapsed)
            if not sent:
                await self._send_text(
                    umo,
                    "图片已生成，但主动发送失败；文件已保存："
                    + "、".join(str(p) for p in paths),
                )
            success = True
            return True
        except asyncio.CancelledError:
            raise
        except ProviderError as exc:
            if record is not None:
                record["error"] = exc.message
            await self._send_text(umo, self._friendly_error(exc))
            return False
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 工具生图失败：{exc!r}")
            message = "❌ 生成失败：插件内部错误，请查看 AstrBot 日志。"
            await self._send_text(umo, message)
            return fail(message)
        finally:
            done.set()
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            limiter.release(user_key, success=success)
            logger.info(
                f"[imggen] 工具生成结束：#{job_id} success={success} "
                f"elapsed={time.monotonic() - started:.1f}s"
            )
            if success:
                self._maybe_cleanup()

    async def _enhance_prompt(self, text: str, umo: str = "") -> str:
        """可选：用 AstrBot 当前对话 LLM 扩写/翻译画面描述；失败回退原文。"""
        settings = self.settings
        if not settings.prompt_enhance or not text:
            return text
        provider = None
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            if callable(getter):
                provider = await getter(umo or None)
            else:
                getter = getattr(self.context, "get_using_provider", None)
                if callable(getter):
                    provider = getter(umo or None)
                    if asyncio.iscoroutine(provider):
                        provider = await provider
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 获取提示词增强模型失败，使用原描述：{exc!r}")
            return text
        if provider is None or not hasattr(provider, "text_chat"):
            logger.info("[imggen] 未找到可用的对话模型，跳过提示词增强")
            return text
        system_prompt = (
            "你是 AI 绘画提示词优化器。把用户的画面描述扩写成具体、可直接用于文生图模型的提示词："
            "补充主体细节、构图、光线、色彩、材质、镜头与氛围，保留原意；"
            "不要添加文字、水印、边框，不要解释，只输出最终提示词。"
            "如果原描述是中文，请输出英文提示词。"
        )
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(prompt=text, system_prompt=system_prompt),
                timeout=settings.prompt_enhance_timeout,
            )
            out = str(getattr(resp, "completion_text", "") or "")
            if not out:
                chain = getattr(resp, "result_chain", None)
                if chain is not None and hasattr(chain, "get_plain_text"):
                    out = str(chain.get_plain_text() or "")
            out = out.strip()
            if out.startswith("```"):
                out = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", out).strip()
            out = out.strip('"“”')
            out = sanitize(out, settings.max_prompt_chars)
            if not out:
                return text
            logger.info(f"[imggen] 提示词增强：{len(text)} -> {len(out)} 字符")
            return out
        except asyncio.TimeoutError:
            logger.warning("[imggen] 提示词增强超时，使用原描述")
            return text
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 提示词增强失败，使用原描述：{exc!r}")
            return text

    @staticmethod
    def _preset_payload(preset) -> dict | None:
        if preset is None:
            return None
        return {
            "id": preset.id,
            "name": preset.name,
            "positive": list(preset.positive),
            "negative": list(preset.negative),
            "english_only": bool(preset.english_only),
        }

    async def _translate_to_english(self, text: str, umo: str = "") -> str:
        """NovelAI/Pony 等英文标签模型：把中文描述转成英文，失败回退原文。"""
        if not text or is_ascii_prompt(text):
            return text
        provider = None
        try:
            getter = getattr(self.context, "get_using_provider_async", None)
            if callable(getter):
                provider = await getter(umo or None)
            else:
                getter = getattr(self.context, "get_using_provider", None)
                if callable(getter):
                    provider = getter(umo or None)
                    if asyncio.iscoroutine(provider):
                        provider = await provider
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 获取翻译模型失败，保留原描述：{exc!r}")
            return text
        if provider is None or not hasattr(provider, "text_chat"):
            logger.info("[imggen] 未找到可用的对话模型，无法把描述翻译成英文")
            return text
        system_prompt = (
            "Translate the following image generation prompt into English. "
            "Keep all style tags, quality tags and weights unchanged. "
            "Do not explain, do not add anything else; output only the English prompt."
        )
        try:
            resp = await asyncio.wait_for(
                provider.text_chat(prompt=text, system_prompt=system_prompt),
                timeout=float(self.settings.prompt_enhance_timeout or 20),
            )
            out = str(getattr(resp, "completion_text", "") or "")
            if not out:
                chain = getattr(resp, "result_chain", None)
                if chain is not None and hasattr(chain, "get_plain_text"):
                    out = str(chain.get_plain_text() or "")
            out = sanitize(out.strip().strip('"“”'), self.settings.max_prompt_chars)
            if out and is_ascii_prompt(out):
                logger.info(
                    f"[imggen] 模型预设英文翻译：{len(text)} -> {len(out)} 字符"
                )
                return out
            return text
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 模型预设英文翻译失败，保留原描述：{exc!r}")
            return text

    async def _prepare_prompt_for_model(
        self, text: str, model_name: str, umo: str = ""
    ) -> tuple[str, object | None]:
        preset = resolve_model_preset(model_name)
        if preset is None or not preset.english_only:
            return text, preset
        if is_ascii_prompt(text):
            return text, preset
        translated = await self._translate_to_english(text, umo)
        return translated, preset

    async def _prepare_negative_for_model(
        self, negative: str, umo: str = "", preset=None
    ) -> str:
        """英文标签模型下把用户单独的负面提示词也转成英文。"""
        text = (negative or "").strip()
        if not text:
            return ""
        if preset is None:
            return text
        if not getattr(preset, "english_only", False):
            return text
        if is_ascii_prompt(text):
            return text
        translated = await self._translate_to_english(text, umo)
        return translated or text

    def _friendly_error(self, exc: ProviderError) -> str:
        # 配置指引类消息本身就是给用户看的，不再套一层“生成失败”
        if exc.message.startswith(("⚠️", "🔒", "🚫", "⏳")):
            return exc.message
        if (
            "不是合法 JSON" in exc.message
            or "响应不完整" in exc.message
            or "下载不完整" in exc.message
        ):
            return (
                "❌ 生成失败：服务商返回的数据不完整或格式异常（常见于中转站截断响应）。"
                "请重试；若持续出现，请检查 base_url 或更换服务商。\n"
                f"详情：{truncate(exc.message, 160)}"
            )
        status = exc.status
        mapping = {
            400: "请求被服务商拒绝（提示词可能触发内容审核，或参数不被该模型支持）",
            401: "鉴权失败：请检查 API Key 是否正确、是否已开通该模型",
            403: "没有权限：该 Key 可能未开通此模型，或来源 IP 受限",
            404: "接口或模型不存在：请检查 base_url 与 model 配置",
            429: "服务商限流或额度不足，请稍后再试",
        }
        head = mapping.get(status or 0, "")
        if not head and status and status >= 500:
            head = "服务商暂时不可用，请稍后重试"
        detail = truncate(exc.message, 300)
        if head and detail and head not in detail:
            return f"❌ 生成失败：{head}\n详情：{truncate(detail, 180)}"
        return f"❌ 生成失败：{detail or head or '未知错误'}"

    def _build_success_result(
        self,
        event: AstrMessageEvent,
        paths: list[Path],
        style: Style,
        results: list[ImageResult],
        final_prompt: str,
        elapsed: float,
        notice: str = "",
        edited: bool = False,
    ):
        first = results[0] if results else None
        dims = f"{first.width}x{first.height}" if first and first.width else ""
        caption = f"🎨 {'图生图完成' if edited else '绘制完成'} · {style.name}"
        if dims:
            caption += f" · {dims}"
        caption += f" · {elapsed:.1f}s"
        if len(paths) > 1:
            caption += f" · {len(paths)} 张"

        chain = []
        if self.settings.show_caption:
            chain.append(Plain(caption))
        if self.settings.show_prompt and final_prompt:
            chain.append(Plain("提示词：" + truncate(final_prompt, 300)))
        if notice:
            chain.append(Plain(notice))
        for path in paths:
            chain.append(Image.fromFileSystem(str(path)))

        try:
            return event.chain_result(chain)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 组装图片消息失败，退回单图发送：{exc!r}")
            try:
                return event.image_result(str(paths[0]))
            except Exception:  # noqa: BLE001
                return event.plain_result(caption)

    def _maybe_cleanup(self) -> None:
        now = time.monotonic()
        if now - self._last_cleanup < 1800:
            return
        self._last_cleanup = now
        try:
            asyncio.get_running_loop().create_task(self._cleanup_async())
        except RuntimeError:  # pragma: no cover - 无运行中循环
            pass

    async def _cleanup_async(self) -> None:
        try:
            if self._store is not None:
                info = await asyncio.to_thread(self._store.cleanup)
                if info.get("deleted"):
                    logger.info(f"[imggen] 自动清理：删除 {info['deleted']} 张旧图")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 自动清理失败：{exc!r}")

    async def _stream(self, event: AstrMessageEvent, args: str, trigger: str = ""):
        """命令与关键词触发的共同生成流程（异步生成器，逐条产出结果）。"""
        if trigger:
            logger.info(f"[imggen] 关键词触发：{trigger}")
        precheck = self._precheck(event)
        if precheck:
            yield event.plain_result(precheck)
            return

        try:
            reference = await self._extract_reference_image(event)
        except ProviderError as exc:
            yield event.plain_result(self._friendly_error(exc))
            return
        if reference is not None and not args.strip():
            args = _DEFAULT_EDIT_PROMPT

        spec = self._parse_request(args)
        if spec.error:
            yield event.plain_result(spec.error)
            return

        block = self._check_prompt(spec.prompt)
        if block:
            yield event.plain_result(block)
            return

        style = spec.style or self._stylebook().get(self.settings.default_style)
        self._ensure()
        limiter = self._limiter
        if limiter is None:  # 防御性：理论上 _ensure 后一定存在
            yield event.plain_result("❌ 插件尚未初始化完成，请稍后重试。")
            return
        user_key = self._user_key(event)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        eff_settings, eff_chain, model_info = self._effective_for_user(user_key)

        try:
            await limiter.acquire(user_key)
        except LimitError as exc:
            yield event.plain_result(f"⏳ {exc.message}")
            return

        success = False
        started = time.monotonic()
        try:
            if self.settings.show_progress:
                action = "改图" if reference is not None else "绘制"
                yield event.plain_result(
                    f"🎨 正在{action} · {style.name} · {spec.ratio} · {spec.count} 张…"
                )

            negative_hint = eff_settings.negative_as_hint and not (
                eff_chain and getattr(eff_chain[0], "supports_negative", False)
            )
            model_name = (model_info or {}).get(
                "model"
            ) or eff_settings.primary.resolved_model()
            prompt_for_generation = (
                spec.prompt
                if reference is not None
                else await self._enhance_prompt(spec.prompt, umo)
            )
            prompt_for_generation, preset = await self._prepare_prompt_for_model(
                prompt_for_generation, model_name, umo
            )
            negative_for_generation = await self._prepare_negative_for_model(
                spec.negative, umo, preset
            )
            final_prompt, negative = build_prompt(
                style,
                prompt_for_generation,
                negative_as_hint=negative_hint,
                preset=preset,
                extra_negative=negative_for_generation,
            )
            results = await self._create_images(
                final_prompt,
                negative,
                spec.count,
                spec.ratio,
                reference=reference,
                settings=eff_settings,
                chain=eff_chain,
            )
            meta = self._history_meta(
                prompt=spec.prompt,
                style=style,
                ratio=spec.ratio,
                count=spec.count,
                final_prompt=final_prompt,
                edited=reference is not None,
                source="chat",
                model_info=model_info,
                negative=spec.negative,
            )
            paths = await asyncio.to_thread(self._save_results, results, meta)
            elapsed = time.monotonic() - started
            success = True
            yield self._build_success_result(
                event,
                paths,
                style,
                results,
                final_prompt,
                elapsed,
                spec.notice,
                edited=reference is not None,
            )
        except ProviderError as exc:
            yield event.plain_result(self._friendly_error(exc))
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            yield event.plain_result("⏱️ 生成超时，请稍后重试或换用更快的模型。")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 生成流程异常：{exc!r}")
            yield event.plain_result("❌ 生成失败：插件内部错误，已记录日志。")
        finally:
            limiter.release(user_key, success=success)
            if success:
                self._maybe_cleanup()

    # ==================================================================
    # 插件页面（WebUI 工作台）
    # ==================================================================

    def _register_web_apis(self, context) -> None:
        """注册 WebUI 页面后端。旧版 AstrBot 没有该 API 时安全跳过。"""
        register = getattr(context, "register_web_api", None)
        if not callable(register):
            logger.info("[imggen] 当前 AstrBot 不支持插件 Web API，跳过界面后端")
            return
        apis = [
            ("state", self.api_state, ["GET"], "工作台状态"),
            ("settings", self.api_settings, ["GET"], "读取可编辑设置"),
            ("save_settings", self.api_save_settings, ["POST"], "保存默认设置"),
            ("switch_model", self.api_switch_model, ["POST"], "切换全局模型"),
            ("save_provider", self.api_save_provider, ["POST"], "新增或编辑提供商"),
            ("delete_provider", self.api_delete_provider, ["POST"], "删除提供商"),
            ("style_list", self.api_style_list, ["GET"], "风格管理列表"),
            ("save_style", self.api_save_style, ["POST"], "新建或编辑风格"),
            (
                "delete_style",
                self.api_delete_style,
                ["POST"],
                "删除自定义/恢复内置风格",
            ),
            ("toggle_style", self.api_toggle_style, ["POST"], "启用或停用风格"),
            ("generate", self.api_generate, ["POST"], "生成图片"),
            ("history", self.api_history, ["GET"], "最近生成"),
            ("thumb", self.api_thumb, ["GET"], "缩略图"),
            ("image", self.api_image, ["GET"], "下载原图"),
            ("cleanup", self.api_cleanup, ["POST"], "清理旧图"),
            ("reload", self.api_reload, ["POST"], "重载配置"),
        ]
        registered = 0
        for endpoint, handler, methods, desc in apis:
            route = f"/{PLUGIN_NAME}/{endpoint}"
            try:
                register(route, handler, methods, desc)
                registered += 1
            except TypeError:
                try:
                    register(
                        route=route, view_handler=handler, methods=methods, desc=desc
                    )
                    registered += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[imggen] 注册接口 {endpoint} 失败：{exc!r}")
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[imggen] 注册接口 {endpoint} 失败：{exc!r}")
        logger.info(f"[imggen] 已注册 {registered} 个界面接口")

    # ---------- 请求/响应小工具 ----------

    @staticmethod
    def _web_ok(data: dict) -> dict:
        return {"status": "ok", "data": data}

    @staticmethod
    def _web_err(message: str) -> dict:
        return {"status": "error", "message": message}

    @staticmethod
    def _req():
        if _web_request is not None:
            return _web_request
        try:
            from quart import request  # type: ignore

            return request
        except Exception:  # noqa: BLE001
            return None

    async def _json_body(self) -> dict:
        req = self._req()
        if req is None:
            return {}
        try:
            try:
                payload = await req.json(default={})
            except TypeError:
                payload = await req.get_json()
        except Exception:  # noqa: BLE001
            return {}
        return payload if isinstance(payload, dict) else {}

    def _query(self, name: str, default=None):
        req = self._req()
        if req is None:
            return default
        try:
            source = getattr(req, "query", None)
            if source is None:
                source = getattr(req, "args", None)
        except Exception:  # noqa: BLE001 - 无请求上下文
            return default
        if source is None:
            return default
        try:
            value = source.get(name, default)
        except Exception:  # noqa: BLE001
            return default
        return default if value is None else value

    def _query_int(self, name: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(self._query(name, default))
        except (TypeError, ValueError):
            value = default
        return max(lo, min(hi, value))

    def _query_str(self, name: str, default: str = "") -> str:
        return str(self._query(name, default) or default)

    async def _serve_file(self, path: Path):
        if _web_file_response is not None:
            try:
                return await _web_file_response(str(path), filename=path.name)
            except TypeError:
                return await _web_file_response(str(path))
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[imggen] file_response 失败，改用 Quart：{exc!r}")
        data = await asyncio.to_thread(path.read_bytes)
        mime = _MIME_BY_SUFFIX.get(path.suffix.lower(), "application/octet-stream")
        try:
            from quart import Response  # type: ignore

            return Response(
                data,
                mimetype=mime,
                headers={"Content-Disposition": f'attachment; filename="{path.name}"'},
            )
        except Exception:  # noqa: BLE001
            return self._web_err("当前运行环境不支持文件下载")

    # ---------- 文件与数据小工具 ----------

    def _resolve_image_path(self, name: str) -> Path:
        name = str(name or "").strip()
        if not _SAFE_IMAGE_NAME.match(name):
            raise ValueError("非法的图片名")
        if self._store is None:
            self._ensure()
        store = self._store
        if store is None:
            raise ValueError("本地存储未初始化")
        root = store.root.resolve()
        path = (root / name).resolve()
        if root != path.parent and root not in path.parents:
            raise ValueError("非法的图片路径")
        if not path.is_file():
            raise ValueError("图片不存在或已被清理")
        return path

    def _make_thumb_data_uri(self, path: Path, max_edge: int = 900) -> str:
        """生成页面用缩略图 data URI；Pillow 不可用时退回原图。"""
        try:
            import io

            from PIL import Image as PILImage

            with PILImage.open(path) as source:
                rgba = source.convert("RGBA")
                # 透明背景合成到白底，避免缩略图发黑
                image = PILImage.new("RGB", rgba.size, (255, 255, 255))
                image.paste(rgba, mask=rgba.split()[-1])
            image.thumbnail((max_edge, max_edge))
            buffer = io.BytesIO()
            image.save(buffer, format="JPEG", quality=85)
            return (
                "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()
            )
        except Exception:  # noqa: BLE001
            try:
                data = path.read_bytes()
                if len(data) <= 2 * 1024 * 1024:
                    mime = _MIME_BY_SUFFIX.get(path.suffix.lower(), "image/png")
                    return f"data:{mime};base64," + base64.b64encode(data).decode()
            except OSError:
                pass
            return ""

    def _image_records(self) -> list[tuple[float, Path, int]]:
        store = self._store
        if store is None or not store.root.exists():
            return []
        records: list[tuple[float, Path, int]] = []
        for path in store.root.rglob("*"):
            if not path.is_file() or not store._is_image(path):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            records.append((stat.st_mtime, path, stat.st_size))
        records.sort(key=lambda item: item[0], reverse=True)
        return records

    def _list_recent_images(self, limit: int = 12, offset: int = 0) -> list[dict]:
        store = self._store
        if store is None:
            return []
        records = self._image_records()
        items = []
        for mtime, path, size in records[
            max(0, offset) : max(0, offset) + max(0, limit)
        ]:
            meta = store.read_meta(path)
            items.append(
                {
                    "name": f"{path.parent.name}/{path.name}",
                    "size": size,
                    "time": datetime.fromtimestamp(mtime).strftime("%m-%d %H:%M"),
                    "prompt": str(meta.get("prompt") or "")[:500],
                    "negative": str(meta.get("negative") or "")[:300],
                    "final_prompt": str(meta.get("final_prompt") or "")[:800],
                    "style_id": str(meta.get("style_id") or ""),
                    "style": str(meta.get("style") or ""),
                    "ratio": str(meta.get("ratio") or ""),
                    "count": int(meta.get("count") or 1),
                    "provider": str(meta.get("provider") or ""),
                    "model": str(meta.get("model") or ""),
                    "edited": bool(meta.get("edited")),
                    "source": str(meta.get("source") or ""),
                    "has_meta": bool(meta),
                }
            )
        return items

    def _count_images(self) -> int:
        return len(self._image_records())

    def _history_meta(
        self,
        *,
        prompt: str,
        style: Style,
        ratio: str,
        count: int,
        final_prompt: str = "",
        edited: bool = False,
        source: str = "",
        model_info: dict | None = None,
        negative: str = "",
    ) -> dict:
        provider = (model_info or {}).get("kind") or self.settings.primary.kind
        model = (model_info or {}).get(
            "model"
        ) or self.settings.primary.resolved_model()
        return {
            "prompt": truncate(prompt, 500),
            "negative": truncate(negative, 300),
            "final_prompt": truncate(final_prompt, 800),
            "style_id": style.id,
            "style": style.name,
            "ratio": ratio,
            "count": int(count or 1),
            "provider": provider,
            "model": model,
            "edited": bool(edited),
            "source": source,
            "created_at": int(time.time()),
        }

    def _save_pairs(
        self, results: list[ImageResult], meta: dict | None = None
    ) -> list[tuple[Path, ImageResult]]:
        """保存图片并保留与 Provider 结果的对应关系。"""
        store = self._store
        if store is None:
            raise ProviderError("本地存储尚未初始化，请稍后重试", retryable=False)
        pairs: list[tuple[Path, ImageResult]] = []
        for result in results:
            try:
                path = store.save(result.content)
                if meta:
                    store.write_meta(path, meta)
                pairs.append((path, result))
            except (ValueError, OSError) as exc:
                logger.warning(f"[imggen] 丢弃一张无效/不可写图片：{exc}")
        if not pairs:
            raise ProviderError("图片校验失败：返回内容不是有效图片", retryable=False)
        return pairs

    def _save_results(
        self, results: list[ImageResult], meta: dict | None = None
    ) -> list[Path]:
        return [path for path, _result in self._save_pairs(results, meta)]

    def _apply_reload(self) -> None:
        """重读配置与自定义风格（命令与界面共用）。"""
        self.settings = RuntimeSettings.from_mapping(self.config)
        inflight = self._limiter.inflight_count() if self._limiter else 0
        if inflight == 0:
            self._limiter = None
        else:
            logger.info("[imggen] 有请求进行中，限流参数将在空闲后生效")
        self._styles = None
        self._store = None
        self._chain = []
        self._catalog_obj = None
        self._breaker.reset()
        self._ensure()

    async def _save_config_file(self) -> tuple[bool, str]:
        """写回 AstrBot 插件配置；返回 (是否持久化, 警告文案)。"""
        saver = getattr(self.config, "save_config", None)
        if not callable(saver):
            return False, "当前 AstrBot 不支持写回配置，重启后可能恢复原值"
        try:
            if asyncio.iscoroutinefunction(saver):
                await saver()
            else:
                await asyncio.to_thread(saver)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 配置文件保存失败：{exc!r}")
            return False, "设置已生效，但写回配置文件失败，重启后可能丢失"
        return True, ""

    # ---------- 接口实现 ----------

    async def api_state(self):
        try:
            self._ensure()
            settings = self.settings
            stats = await asyncio.to_thread(self._store.stats) if self._store else {}
            recent = await asyncio.to_thread(self._list_recent_images, 12)
            styles = (
                [
                    {
                        "id": style.id,
                        "name": style.name,
                        "category": style.category,
                        "summary": style.summary,
                        "ratio": style.ratio,
                        "prefix": style.prefix,
                        "suffix": style.suffix,
                        "negative": style.negative,
                        "aliases": list(style.aliases),
                    }
                    for style in self._styles.styles.values()
                ]
                if self._styles
                else []
            )
            backup = None
            if settings.backup is not None:
                backup = {
                    "kind": settings.backup.kind,
                    "model": settings.backup.resolved_model(),
                    "base_url": settings.backup.resolved_base_url(),
                    "ready": settings.backup.ready(),
                }
            return self._web_ok(
                {
                    "version": PLUGIN_VERSION,
                    "provider": {
                        "kind": settings.primary.kind,
                        "model": settings.primary.resolved_model(),
                        "base_url": settings.primary.resolved_base_url(),
                        "ready": settings.primary.ready(),
                        "edit": any(
                            getattr(provider, "supports_edit", False)
                            for provider in self._chain
                        ),
                    },
                    "backup": backup,
                    "settings": {
                        "default_ratio": settings.default_ratio,
                        "default_style": settings.default_style,
                        "max_images": settings.max_images,
                        "default_images": settings.default_images,
                        "max_prompt_chars": settings.max_prompt_chars,
                        "show_prompt": settings.show_prompt,
                    },
                    "styles": styles,
                    "storage": stats,
                    "history": recent,
                    "queue": self._limiter.snapshot() if self._limiter else {},
                    "breaker": self._breaker.snapshot(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 界面状态读取失败：{exc!r}")
            return self._web_err("状态读取失败，请查看 AstrBot 日志")

    async def api_settings(self):
        """返回模型大列表、提供商配置与全局默认值；密钥只返回掩码。"""
        try:
            self._ensure()
            settings = self.settings
            book = self._stylebook()
            catalog = self._catalog()

            providers = []
            for row in catalog.providers_summary():
                edit = catalog.provider_edit_data(row["id"]) or {}
                item = dict(row)
                item["api_key_masked"] = _mask_secret(edit.get("api_key", ""))
                providers.append(item)
            models = catalog.all_models()
            active = catalog.active_model() or {}
            active_preset = resolve_model_preset(active.get("model", ""))
            provider_kinds = [
                {
                    "id": kind,
                    "label": _PROVIDER_LABELS.get(kind, kind),
                    "default_model": DEFAULT_MODELS.get(kind, ""),
                    "default_base_url": (
                        "" if kind == "mock" else DEFAULT_BASE_URLS.get(kind, "")
                    ),
                    "models": list(_PROVIDER_MODELS.get(kind, ())),
                    "needs_key": kind != "mock",
                }
                for kind in PROVIDER_KINDS
            ]
            backup_provider = as_str(
                _config_value(self.config, "backup_provider", "mock")
            ).lower()
            if backup_provider not in PROVIDER_KINDS:
                backup_provider = "mock"
            backup_key = (
                settings.backup.api_key
                if settings.backup is not None
                else as_str(_config_value(self.config, "backup_api_key", ""))
                or as_str(os.environ.get("IMGGEN_BACKUP_API_KEY", ""))
            )
            styles = [
                {"id": style.id, "name": style.name, "category": style.category}
                for style in book.styles.values()
            ]
            return self._web_ok(
                {
                    "models": models,
                    "providers": providers,
                    "active_uid": catalog.active_uid,
                    "active_model": active,
                    "model_preset": self._preset_payload(active_preset),
                    "provider_kinds": provider_kinds,
                    "openai_response_format": settings.openai_response_format,
                    "backup_enabled": as_bool(
                        _config_value(self.config, "backup_enabled", False), False
                    ),
                    "backup_provider": backup_provider,
                    "backup_model": as_str(
                        _config_value(self.config, "backup_model", "")
                    )
                    or DEFAULT_MODELS.get(backup_provider, ""),
                    "backup_base_url": as_str(
                        _config_value(self.config, "backup_base_url", "")
                    )
                    or (
                        ""
                        if backup_provider == "mock"
                        else DEFAULT_BASE_URLS.get(backup_provider, "")
                    ),
                    "backup_api_key_masked": _mask_secret(backup_key),
                    "backup_has_api_key": bool(backup_key),
                    "default_style": settings.default_style,
                    "default_ratio": settings.default_ratio,
                    "default_images": settings.default_images,
                    "max_images": settings.max_images,
                    "prompt_enhance": settings.prompt_enhance,
                    "prompt_enhance_timeout": settings.prompt_enhance_timeout,
                    "ratios": list(RATIOS.keys()),
                    "styles": styles,
                    "quality_options": list(_QUALITY_OPTIONS),
                    "response_formats": list(_RESPONSE_FORMATS),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 设置读取失败：{exc!r}")
            return self._web_err("设置读取失败，请查看 AstrBot 日志")

    async def api_save_settings(self):
        """保存全局默认值、备用线路和提示词增强设置。"""
        try:
            payload = await self._json_body()
            self._ensure()
            settings = self.settings
            book = self._stylebook()

            response_format = as_str(
                payload.get("openai_response_format", settings.openai_response_format)
            ).lower()
            if response_format not in _RESPONSE_FORMATS:
                return self._web_err("返回格式不合法")

            backup_enabled = as_bool(payload.get("backup_enabled", False), False)
            backup_provider = as_str(payload.get("backup_provider", "mock")).lower()
            if backup_provider not in PROVIDER_KINDS:
                return self._web_err(
                    f"不支持的备用服务商：{truncate(backup_provider, 40)}"
                )
            backup_model = as_str(payload.get("backup_model", ""))[:200]
            backup_base_url = as_str(payload.get("backup_base_url", ""))[:500]
            if backup_base_url and not backup_base_url.lower().startswith(
                ("http://", "https://")
            ):
                return self._web_err("备用接口地址必须以 http:// 或 https:// 开头")
            backup_api_key = as_str(payload.get("backup_api_key", ""))
            if len(backup_api_key) > 500:
                return self._web_err("备用 API Key 过长，请检查是否粘贴了多余内容")
            clear_backup_key = as_bool(
                payload.get("clear_backup_api_key", False), False
            )

            raw_style = as_str(payload.get("default_style", settings.default_style))
            style = (
                book.resolve(raw_style)
                if raw_style
                else book.get(settings.default_style)
            )
            if style is None:
                return self._web_err(f"未知风格：{truncate(raw_style, 40)}")

            raw_ratio = as_str(payload.get("default_ratio", settings.default_ratio))
            ratio = parse_ratio(raw_ratio, "") if raw_ratio else settings.default_ratio
            if not ratio:
                return self._web_err(f"不支持的比例：{truncate(raw_ratio, 20)}")

            default_images = as_int(
                payload.get("default_images", settings.default_images),
                settings.default_images,
                1,
                settings.max_images,
            )
            prompt_enhance = as_bool(
                payload.get("prompt_enhance", settings.prompt_enhance),
                settings.prompt_enhance,
            )
            prompt_enhance_timeout = as_int(
                payload.get("prompt_enhance_timeout", settings.prompt_enhance_timeout),
                int(settings.prompt_enhance_timeout),
                3,
                120,
            )

            updates = {
                "openai_response_format": response_format,
                "backup_enabled": backup_enabled,
                "backup_provider": backup_provider,
                "backup_model": backup_model,
                "backup_base_url": backup_base_url,
                "default_style": style.id,
                "default_ratio": ratio,
                "default_images": default_images,
                "prompt_enhance": prompt_enhance,
                "prompt_enhance_timeout": prompt_enhance_timeout,
            }
            if backup_api_key:
                updates["backup_api_key"] = backup_api_key
            elif clear_backup_key:
                updates["backup_api_key"] = ""

            try:
                for key, value in updates.items():
                    self.config[key] = value
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[imggen] 写入插件配置失败：{exc!r}")
                return self._web_err("写入插件配置失败，请查看 AstrBot 日志")

            persisted, warning = await self._save_config_file()
            self._apply_reload()
            ready = self.settings.chain_ready()
            if not ready:
                warning = (
                    warning + "；" if warning else ""
                ) + "当前模型尚未配置完整（检查 API Key / 模型）"
            catalog = self._catalog()
            return self._web_ok(
                {
                    "persisted": persisted,
                    "warning": warning,
                    "ready": ready,
                    "active_model": catalog.active_model() or {},
                    "active_uid": catalog.active_uid,
                    "default_style": self.settings.default_style,
                    "default_ratio": self.settings.default_ratio,
                    "default_images": self.settings.default_images,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 保存设置失败：{exc!r}")
            return self._web_err("保存设置失败，请查看 AstrBot 日志")

    async def api_switch_model(self):
        """切换全局当前模型（WebUI 大列表用）。"""
        try:
            payload = await self._json_body()
            self._ensure()
            catalog = self._catalog()
            uid = as_str(payload.get("uid") or payload.get("model_uid"))
            if not uid:
                query = as_str(payload.get("query") or payload.get("model"))
                matches = catalog.find_models(query) if query else []
                if len(matches) == 1:
                    uid = matches[0]["uid"]
            if not uid:
                return self._web_err("请选择一个模型")
            try:
                catalog.set_active(uid)
            except CatalogError as exc:
                return self._web_err(exc.message)
            self._apply_reload()
            return self._web_ok(
                {
                    "ready": self.settings.chain_ready(),
                    "active_uid": catalog.active_uid,
                    "active_model": catalog.active_model() or {},
                    "model_preset": self._preset_payload(
                        resolve_model_preset(
                            (catalog.active_model() or {}).get("model", "")
                        )
                    ),
                    "models": catalog.all_models(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 切换模型失败：{exc!r}")
            return self._web_err("切换模型失败，请查看 AstrBot 日志")

    async def api_save_provider(self):
        """新增或编辑一个模型提供商（可挂多个模型）。"""
        try:
            payload = await self._json_body()
            self._ensure()
            catalog = self._catalog()
            provider_id = as_str(payload.get("id"))
            existing = catalog.provider_edit_data(provider_id) if provider_id else None
            if provider_id and existing is None:
                return self._web_err("提供商不存在，请刷新后重试")

            name = as_str(payload.get("name"))[:60]
            kind = as_str(payload.get("kind")).lower()
            if kind not in PROVIDER_KINDS:
                return self._web_err(f"不支持的服务商类型：{truncate(kind, 30)}")
            base_url = as_str(payload.get("base_url"))[:500]
            quality = as_str(payload.get("quality", "auto")).lower() or "auto"
            if quality not in _QUALITY_OPTIONS:
                return self._web_err("画质选项不合法")
            api_key = as_str(payload.get("api_key"))
            if len(api_key) > 500:
                return self._web_err("API Key 过长，请检查是否粘贴了多余内容")
            clear_key = as_bool(payload.get("clear_api_key", False), False)
            if existing is None:
                effective_key = api_key
            elif api_key:
                effective_key = api_key
            elif clear_key:
                effective_key = ""
            else:
                effective_key = existing["api_key"]

            raw_models = payload.get("models")
            try:
                if provider_id:
                    catalog.update_provider(
                        provider_id,
                        name=name,
                        kind=kind,
                        base_url=base_url,
                        api_key=effective_key,
                        quality=quality,
                        models=raw_models,
                    )
                    message = "提供商已更新"
                else:
                    provider_id = catalog.add_provider(
                        name=name,
                        kind=kind,
                        base_url=base_url,
                        api_key=effective_key,
                        quality=quality,
                        models=raw_models,
                    )
                    message = "提供商已添加"
            except CatalogError as exc:
                return self._web_err(exc.message)
            self._apply_reload()
            catalog = self._catalog()
            providers = []
            for row in catalog.providers_summary():
                edit = catalog.provider_edit_data(row["id"]) or {}
                item = dict(row)
                item["api_key_masked"] = _mask_secret(edit.get("api_key", ""))
                providers.append(item)
            return self._web_ok(
                {
                    "message": message,
                    "provider": next(
                        (item for item in providers if item["id"] == provider_id), None
                    ),
                    "providers": providers,
                    "models": catalog.all_models(),
                    "active_uid": catalog.active_uid,
                    "active_model": catalog.active_model() or {},
                    "model_preset": self._preset_payload(
                        resolve_model_preset(
                            (catalog.active_model() or {}).get("model", "")
                        )
                    ),
                    "ready": self.settings.chain_ready(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 保存提供商失败：{exc!r}")
            return self._web_err("保存提供商失败，请查看 AstrBot 日志")

    async def api_delete_provider(self):
        try:
            payload = await self._json_body()
            self._ensure()
            catalog = self._catalog()
            provider_id = as_str(payload.get("id"))
            try:
                catalog.delete_provider(provider_id)
            except CatalogError as exc:
                return self._web_err(exc.message)
            self._apply_reload()
            catalog = self._catalog()
            providers = []
            for row in catalog.providers_summary():
                edit = catalog.provider_edit_data(row["id"]) or {}
                item = dict(row)
                item["api_key_masked"] = _mask_secret(edit.get("api_key", ""))
                providers.append(item)
            return self._web_ok(
                {
                    "providers": providers,
                    "models": catalog.all_models(),
                    "active_uid": catalog.active_uid,
                    "active_model": catalog.active_model() or {},
                    "model_preset": self._preset_payload(
                        resolve_model_preset(
                            (catalog.active_model() or {}).get("model", "")
                        )
                    ),
                    "ready": self.settings.chain_ready(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 删除提供商失败：{exc!r}")
            return self._web_err("删除提供商失败，请查看 AstrBot 日志")

    async def api_style_list(self):
        try:
            self._ensure()
            rows = await asyncio.to_thread(self._style_admin_rows)
            return self._web_ok({"styles": rows})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 风格列表读取失败：{exc!r}")
            return self._web_err("风格列表读取失败，请查看日志")

    async def api_save_style(self):
        try:
            payload = await self._json_body()
            self._ensure()
            try:
                style_id, fields = self._parse_style_payload(payload)
            except ValueError as exc:
                return self._web_err(str(exc))
            raw = self._load_styles_raw()
            builtin_ids = {style.id for style in BUILTIN_STYLES}
            if style_id in builtin_ids:
                raw["override"][style_id] = fields
                raw["styles"].pop(style_id, None)
            else:
                is_new = style_id not in raw["styles"]
                raw["styles"][style_id] = fields
                raw["override"].pop(style_id, None)
                if is_new and style_id in raw["disable"]:
                    raw["disable"].remove(style_id)
            try:
                await asyncio.to_thread(self._save_styles_raw, raw)
            except OSError as exc:
                logger.error(f"[imggen] 保存 styles.json 失败：{exc!r}")
                return self._web_err("保存风格失败，请查看日志")
            self._apply_reload()
            rows = await asyncio.to_thread(self._style_admin_rows)
            row = next((item for item in rows if item["id"] == style_id), None)
            return self._web_ok({"style": row, "styles": rows})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 保存风格失败：{exc!r}")
            return self._web_err("保存风格失败，请查看日志")

    async def api_delete_style(self):
        try:
            payload = await self._json_body()
            self._ensure()
            style_id = as_str(payload.get("id")).strip().lower()
            if not style_id:
                return self._web_err("缺少风格 id")
            raw = self._load_styles_raw()
            builtin_ids = {style.id for style in BUILTIN_STYLES}
            if style_id in builtin_ids:
                if style_id not in raw["override"]:
                    return self._web_err("内置风格没有自定义覆盖，无需恢复")
                raw["override"].pop(style_id, None)
                raw["styles"].pop(style_id, None)
                action = "已恢复内置默认"
            else:
                if style_id not in raw["styles"]:
                    return self._web_err("自定义风格不存在")
                raw["styles"].pop(style_id, None)
                raw["override"].pop(style_id, None)
                if style_id in raw["disable"]:
                    raw["disable"].remove(style_id)
                action = "已删除自定义风格"
            try:
                await asyncio.to_thread(self._save_styles_raw, raw)
            except OSError as exc:
                logger.error(f"[imggen] 保存 styles.json 失败：{exc!r}")
                return self._web_err("删除风格失败，请查看日志")
            self._apply_reload()
            rows = await asyncio.to_thread(self._style_admin_rows)
            return self._web_ok({"action": action, "styles": rows})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 删除风格失败：{exc!r}")
            return self._web_err("删除风格失败，请查看日志")

    async def api_toggle_style(self):
        try:
            payload = await self._json_body()
            self._ensure()
            style_id = as_str(payload.get("id")).strip().lower()
            enabled = as_bool(payload.get("enabled", True), True)
            raw = self._load_styles_raw()
            builtin_ids = {style.id for style in BUILTIN_STYLES}
            if style_id not in builtin_ids and style_id not in raw["styles"]:
                return self._web_err("风格不存在")
            if enabled:
                raw["disable"] = [x for x in raw["disable"] if x != style_id]
            elif style_id not in raw["disable"]:
                raw["disable"].append(style_id)
            try:
                await asyncio.to_thread(self._save_styles_raw, raw)
            except OSError as exc:
                logger.error(f"[imggen] 保存 styles.json 失败：{exc!r}")
                return self._web_err("切换风格状态失败，请查看日志")
            self._apply_reload()
            rows = await asyncio.to_thread(self._style_admin_rows)
            return self._web_ok({"enabled": enabled, "styles": rows})
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 切换风格状态失败：{exc!r}")
            return self._web_err("切换风格状态失败，请查看日志")

    async def api_generate(self):
        try:
            payload = await self._json_body()
            self._ensure()
            settings = self.settings
            if not settings.chain_ready():
                return self._web_err(
                    "还没有可用的生图服务，请先在插件配置中填写 API Key / 模型"
                )

            prompt = sanitize(
                str(payload.get("prompt") or ""), settings.max_prompt_chars
            )
            reference = None
            raw_image = str(payload.get("image") or "").strip()
            if raw_image:
                try:
                    reference = self._parse_reference_payload(raw_image)
                except ProviderError as exc:
                    return self._web_err(exc.message)
            if not prompt:
                if reference is not None:
                    prompt = _DEFAULT_EDIT_PROMPT
                else:
                    return self._web_err("请先填写画面描述")
            block = self._check_prompt(prompt)
            if block:
                return self._web_err(block)

            book = self._stylebook()
            raw_style = str(payload.get("style") or "").strip()
            style: Style | None = None
            if raw_style and raw_style.lower() not in ("auto", "自动"):
                style = book.resolve(raw_style)
            if style is None:
                style = book.detect(prompt) or book.get(settings.default_style)

            ratio = parse_ratio(
                payload.get("ratio") or style.ratio or settings.default_ratio,
                settings.default_ratio,
            )
            try:
                raw_count = int(payload.get("count") or 0)
            except (TypeError, ValueError):
                raw_count = 0
            count = settings.allowed_images(raw_count or None)
            extra_negative = sanitize(str(payload.get("negative") or ""), 300)

            limiter = self._limiter
            if limiter is None:
                return self._web_err("插件尚未初始化完成，请稍后重试")
            try:
                await limiter.acquire_slot()
            except LimitError as exc:
                return self._web_err(exc.message)

            started = time.monotonic()
            try:
                negative_hint = settings.negative_as_hint and not (
                    self._chain and getattr(self._chain[0], "supports_negative", False)
                )
                prompt_for_generation = (
                    prompt
                    if reference is not None
                    else await self._enhance_prompt(prompt)
                )
                model_name = settings.primary.resolved_model()
                prompt_for_generation, preset = await self._prepare_prompt_for_model(
                    prompt_for_generation, model_name
                )
                negative_for_generation = await self._prepare_negative_for_model(
                    extra_negative, "", preset
                )
                final_prompt, negative = build_prompt(
                    style,
                    prompt_for_generation,
                    negative_as_hint=negative_hint,
                    preset=preset,
                    extra_negative=negative_for_generation,
                )
                timeout = settings.request_timeout * (len(self._chain) + 1) + 30
                results = await asyncio.wait_for(
                    self._create_images(
                        final_prompt, negative, count, ratio, reference=reference
                    ),
                    timeout=timeout,
                )
                meta = self._history_meta(
                    prompt=prompt,
                    style=style,
                    ratio=ratio,
                    count=count,
                    final_prompt=final_prompt,
                    edited=reference is not None,
                    source="web",
                    negative=extra_negative,
                )
                pairs = await asyncio.to_thread(self._save_pairs, results, meta)
                images = []
                for path, result in pairs:
                    thumb = await asyncio.to_thread(self._make_thumb_data_uri, path)
                    images.append(
                        {
                            "name": f"{path.parent.name}/{path.name}",
                            "thumb": thumb,
                            "width": result.width or 0,
                            "height": result.height or 0,
                            "provider": result.provider,
                            "model": result.model,
                        }
                    )
                elapsed = time.monotonic() - started
                self._maybe_cleanup()
                return self._web_ok(
                    {
                        "images": images,
                        "style": {"id": style.id, "name": style.name},
                        "ratio": ratio,
                        "count": len(images),
                        "elapsed": round(elapsed, 1),
                        "prompt": final_prompt,
                        "provider": images[0]["provider"] if images else "",
                        "model": images[0]["model"] if images else "",
                        "edited": reference is not None,
                    }
                )
            except asyncio.TimeoutError:
                return self._web_err("生成超时，请稍后重试或换用更快的模型")
            except ProviderError as exc:
                return self._web_err(
                    self._friendly_error(exc).replace("❌ 生成失败：", "")
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[imggen] 界面生成失败：{exc!r}")
                return self._web_err("生成失败：插件内部错误，请查看 AstrBot 日志")
            finally:
                limiter.release_slot()
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 界面生成请求异常：{exc!r}")
            return self._web_err("请求处理失败，请查看 AstrBot 日志")

    async def api_history(self):
        try:
            self._ensure()
            limit = self._query_int("limit", 60, 1, 200)
            offset = self._query_int("offset", 0, 0, 10_000_000)
            items = await asyncio.to_thread(self._list_recent_images, limit, offset)
            total = await asyncio.to_thread(self._count_images)
            return self._web_ok(
                {
                    "items": items,
                    "total": total,
                    "offset": offset,
                    "limit": limit,
                    "has_more": offset + len(items) < total,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 历史读取失败：{exc!r}")
            return self._web_err("历史读取失败，请查看日志")

    async def api_thumb(self):
        try:
            self._ensure()
            name = self._query_str("name")
            path = self._resolve_image_path(name)
            thumb = await asyncio.to_thread(self._make_thumb_data_uri, path)
            return self._web_ok({"name": name, "thumb": thumb})
        except ValueError as exc:
            return self._web_err(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 缩略图读取失败：{exc!r}")
            return self._web_err("缩略图读取失败")

    async def api_image(self):
        try:
            self._ensure()
            path = self._resolve_image_path(self._query_str("name"))
            return await self._serve_file(path)
        except ValueError as exc:
            return self._web_err(str(exc))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 原图读取失败：{exc!r}")
            return self._web_err("原图读取失败，请查看日志")

    async def api_cleanup(self):
        try:
            self._ensure()
            if self._store is None:
                return self._web_err("本地存储未初始化")
            info = await asyncio.to_thread(self._store.cleanup)
            return self._web_ok(info)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 清理失败：{exc!r}")
            return self._web_err("清理失败，请查看日志")

    async def api_reload(self):
        try:
            self._apply_reload()
            return self._web_ok(
                {
                    "styles": len(self._styles.styles) if self._styles else 0,
                    "providers": len(self._chain),
                    "ready": self.settings.chain_ready(),
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 界面重载失败：{exc!r}")
            return self._web_err("重载失败，请查看日志")

    # ==================================================================
    # 命令
    # ==================================================================

    @filter.command("画", alias={"绘画", "画图", "生图", "draw", "imagine", "绘制"})
    async def draw_cmd(self, event: AstrMessageEvent):
        """生图主命令：/画 <描述>（可加 风格、--比例、--n）"""
        if not self._claim(event):
            return
        args = strip_command(self._message_text(event), COMMAND_NAMES)
        async for result in self._stream(event, args):
            yield result

    @filter.command("画风", alias={"风格", "画风列表"})
    async def styles_cmd(self, event: AstrMessageEvent):
        """查看风格列表或某个风格的模板：/画风 [详情 名称]"""
        arg = strip_command(self._message_text(event), STYLE_COMMAND_NAMES).strip()
        book = self._stylebook()

        if arg.startswith(("详情", "查看")):
            name = arg[2:].strip()
            style = book.resolve(name) if name else None
            if style is None:
                yield event.plain_result(
                    f"未找到风格「{name}」。发送 /画风 查看全部风格。"
                )
                return
            yield event.plain_result(self._style_detail(style))
            return

        if arg and arg not in ("列表", "全部", "list", "all"):
            style = book.resolve(arg)
            if style is None:
                yield event.plain_result(
                    f"未找到风格「{arg}」。发送 /画风 查看全部风格。"
                )
                return
            yield event.plain_result(self._style_detail(style))
            return

        lines = [f"🎨 可用风格（{len(book.styles)} 种）"]
        for category, styles in book.grouped().items():
            names = "、".join(f"{s.name}" for s in styles)
            lines.append(f"【{category}】{names}")
        lines.append("用法：/画 国风水墨 山间小筑；/画风 详情 国风水墨 查看模板。")
        yield event.plain_result("\n".join(lines))

    @filter.command("画状态", alias={"生图状态", "绘图状态"})
    async def status_cmd(self, event: AstrMessageEvent):
        """查看当前服务商、队列、额度与本地存储状态。"""
        try:
            self._ensure()
            user_key = self._user_key(event)
            catalog = self._catalog()
            eff_settings, _chain, user_info = self._effective_for_user(user_key)
            active_info = catalog.active_model() or {}
            lines = ["【绘影生图 · 状态】", f"版本：{PLUGIN_VERSION}"]
            if user_info:
                personal = catalog.user_uid(user_key) != catalog.active_uid
                suffix = "（个人）" if personal else "（跟随全局）"
                lines.append(
                    f"我的模型：{user_info['provider_name']} · "
                    f"{user_info['kind']} · {user_info['model']}{suffix}"
                )
            if active_info:
                lines.append(
                    f"全局模型：{active_info['provider_name']} · "
                    f"{active_info['kind']} · {active_info['model']}"
                )
            settings = eff_settings
            lines.append(
                f"服务商：{settings.primary.describe()}"
                f"（{'可用' if settings.primary.ready() else '未配置完整'}）"
            )
            if settings.backup is not None:
                lines.append(
                    f"备用：{settings.backup.describe()}"
                    f"（{'可用' if settings.backup.ready() else '未配置完整'}）"
                )
            lines.append(f"风格数：{len(self._styles.styles) if self._styles else 0}")
            if self._limiter is not None:
                snap = self._limiter.snapshot(self._user_key(event))
                lines.append(
                    f"并发：{snap['inflight']}/{snap['max_concurrency']}，排队 {snap['waiting']}"
                )
                limit = settings.daily_limit or "不限"
                lines.append(
                    f"今日总量：{snap['total_today']} · 你今日：{snap.get('user_today', 0)}/{limit}"
                )
            if self._store is not None:
                stats = await asyncio.to_thread(self._store.stats)
                lines.append(
                    f"本地图片：{stats['count']} 张 / {stats['bytes'] / 1048576:.1f}MB"
                )
                lines.append(f"存储目录：{stats['root']}")
            opened = self._breaker.snapshot()
            if opened:
                lines.append(
                    "熔断："
                    + "、".join(
                        f"{key.split('|', 1)[0]} 约 {int(wait)} 秒"
                        for key, wait in opened.items()
                    )
                )
            active_jobs = [
                job
                for job in self._tool_jobs.values()
                if job.get("status") in ("queued", "running")
            ]
            if active_jobs:
                lines.append(f"后台任务：{len(active_jobs)} 个（/画任务 查看）")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 状态查询失败：{exc!r}")
            yield event.plain_result("❌ 状态查询失败，请查看日志。")

    @filter.command("画服务商", alias={"生图服务商", "画线路", "切换服务商"})
    async def providers_cmd(self, event: AstrMessageEvent):
        """查看提供商，或切换到某个提供商的第一个模型。"""
        try:
            self._ensure()
            catalog = self._catalog()
            user_key = self._user_key(event)
            raw = strip_command(
                self._message_text(event), PROVIDER_COMMAND_NAMES
            ).strip()
            if not raw or raw.lower() in ("列表", "list", "ls", "状态"):
                lines = ["【绘影生图 · 提供商】"]
                current_provider = (catalog.user_model(user_key) or {}).get(
                    "provider_id", ""
                )
                for row in catalog.providers_summary():
                    mark = "●" if row["id"] == current_provider else "○"
                    lines.append(
                        f"{mark} {row['name']}（{row['id']}）· {row['kind']} · "
                        f"{row['model_count']} 个模型"
                    )
                    lines.append("   " + "、".join(row["models"][:8]))
                lines.append(
                    "切换：/画服务商 <名称> 用该提供商第一个模型；/画模型 查看所有模型"
                )
                yield event.plain_result("\n".join(lines))
                return

            global_switch = False
            query = raw
            for prefix in ("全局 ", "全局"):
                if query.startswith(prefix):
                    global_switch = True
                    query = query[len(prefix) :].strip()
                    break
            if global_switch and not self._is_admin(event):
                yield event.plain_result("🔒 仅管理员可切换全局模型。")
                return
            target = None
            lowered = query.casefold()
            for row in catalog.providers_summary():
                if row["id"].casefold() == lowered or row["name"].casefold() == lowered:
                    target = row
                    break
            if target is None:
                yield event.plain_result(
                    f"没找到提供商「{truncate(query, 40)}」，发送 /画服务商 查看列表。"
                )
                return
            uid = catalog.uid(target["id"], target["models"][0])
            if global_switch:
                catalog.set_active(uid)
                self._apply_reload()
                message = (
                    f"✅ 全局模型已切换到：{target['name']} · {target['models'][0]}"
                )
            else:
                catalog.set_user_model(user_key, uid)
                message = (
                    f"✅ 你的模型已切换到：{target['name']} · {target['models'][0]}"
                )
            yield event.plain_result(message)
        except CatalogError as exc:
            yield event.plain_result(f"❌ {exc.message}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 切换提供商失败：{exc!r}")
            yield event.plain_result("❌ 切换提供商失败，请查看日志。")

    @filter.command("画模型", alias={"生图模型", "切换模型", "画模型列表"})
    async def models_cmd(self, event: AstrMessageEvent):
        """查看所有模型，或切换自己的模型：/画模型 <编号|模型名|提供商/模型>。"""
        try:
            self._ensure()
            catalog = self._catalog()
            user_key = self._user_key(event)
            rows = catalog.all_models()
            current_uid = catalog.user_uid(user_key)
            raw = strip_command(self._message_text(event), MODEL_COMMAND_NAMES).strip()

            if not raw or raw.lower() in ("列表", "list", "ls"):
                lines = ["【绘影生图 · 模型列表】"]
                for index, row in enumerate(rows, 1):
                    mark = "●" if row["uid"] == current_uid else "○"
                    lines.append(
                        f"{mark} {index}. {row['provider_name']} · "
                        f"{row['model']}（{row['kind']}）"
                    )
                current = catalog.model_info(current_uid) or {}
                if current:
                    personal = current_uid != catalog.active_uid
                    suffix = "（个人）" if personal else "（全局）"
                    lines.append(
                        f"当前：{current['provider_name']} · {current['model']}{suffix}"
                    )
                lines.append(
                    "切换：/画模型 <编号|模型名|提供商/模型>（个人）；"
                    "管理员加「全局」前缀切全局；/画模型 默认 恢复跟随全局"
                )
                yield event.plain_result("\n".join(lines))
                return

            if raw in ("默认", "跟随全局", "重置", "reset", "default"):
                catalog.clear_user_model(user_key)
                info = catalog.active_model() or {}
                yield event.plain_result(
                    f"✅ 已恢复跟随全局模型：{info.get('provider_name', '')} · "
                    f"{info.get('model', '')}"
                )
                return

            global_switch = False
            query = raw
            for prefix in ("全局 ", "全局"):
                if query.startswith(prefix):
                    global_switch = True
                    query = query[len(prefix) :].strip()
                    break
            if global_switch and not self._is_admin(event):
                yield event.plain_result("🔒 仅管理员可切换全局模型。")
                return

            match: dict | None = None
            if query.isdigit():
                index = int(query)
                if 1 <= index <= len(rows):
                    match = rows[index - 1]
            if match is None:
                candidates = catalog.find_models(query)
                if len(candidates) == 1:
                    match = candidates[0]
                elif len(candidates) > 1:
                    preview = "、".join(
                        f"{row['provider_name']}/{row['model']}"
                        for row in candidates[:6]
                    )
                    yield event.plain_result(
                        f"匹配到多个模型：{preview}。\n"
                        "请用编号，或「提供商/模型」精确指定。"
                    )
                    return
            if match is None:
                yield event.plain_result(
                    f"没找到模型「{truncate(query, 40)}」，发送 /画模型 查看列表。"
                )
                return
            if global_switch:
                catalog.set_active(match["uid"])
                self._apply_reload()
                message = (
                    f"✅ 全局模型已切换到：{match['provider_name']} · {match['model']}"
                )
            else:
                catalog.set_user_model(user_key, match["uid"])
                message = (
                    f"✅ 你的模型已切换到：{match['provider_name']} · {match['model']}"
                )
            yield event.plain_result(message)
        except CatalogError as exc:
            yield event.plain_result(f"❌ {exc.message}")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 切换模型失败：{exc!r}")
            yield event.plain_result("❌ 切换模型失败，请查看日志。")

    @filter.command("画任务", alias={"生图任务", "绘图任务"})
    async def tasks_cmd(self, event: AstrMessageEvent):
        """查看自己的 AI 生图后台任务。"""
        try:
            self._ensure()
            jobs = self._visible_jobs(event)
            active = [job for job in jobs if job.get("status") in ("queued", "running")]
            finished = [
                job for job in jobs if job.get("status") not in ("queued", "running")
            ][:5]
            lines = ["【绘影生图 · 任务】"]
            if active:
                lines.extend(self._format_job(job) for job in active)
            else:
                lines.append("没有进行中的任务。")
            if finished:
                lines.append("最近：")
                lines.extend(self._format_job(job) for job in finished)
            lines.append("用 /画取消 <编号|全部> 取消任务。")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 任务查询失败：{exc!r}")
            yield event.plain_result("❌ 任务查询失败，请查看日志。")

    @filter.command("画取消", alias={"取消生图", "取消绘图"})
    async def cancel_cmd(self, event: AstrMessageEvent):
        """取消自己的后台生图任务：/画取消 <编号|全部>。"""
        try:
            self._ensure()
            args = strip_command(
                self._message_text(event), ("画取消", "取消生图", "取消绘图")
            ).strip()
            target = args.split()[0].lstrip("#") if args else ""
            jobs = self._visible_jobs(event)
            if target and target.lower() not in ("全部", "all", "*"):
                job = next((item for item in jobs if item.get("id") == target), None)
                if job is None:
                    yield event.plain_result(
                        f"没找到任务 #{target}，可用 /画任务 查看自己的任务。"
                    )
                    return
                targets = [job]
            else:
                targets = [
                    job for job in jobs if job.get("status") in ("queued", "running")
                ]
            if not targets:
                yield event.plain_result("没有可取消的任务。")
                return
            cancelled = 0
            for job in targets:
                if job.get("status") == "queued":
                    job["status"] = "cancelled"
                    job["finished_at"] = time.time()
                    cancelled += 1
                elif job.get("status") == "running":
                    task = job.get("task")
                    if task is not None:
                        task.cancel()
                    else:
                        job["cancel_requested"] = True
                    cancelled += 1
            yield event.plain_result(f"已取消 {cancelled} 个任务。")
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 取消任务失败：{exc!r}")
            yield event.plain_result("❌ 取消任务失败，请查看日志。")

    @filter.command("画清理", alias={"清理生图"})
    async def cleanup_cmd(self, event: AstrMessageEvent):
        """管理员：立即按保留策略清理本地图片。"""
        if not self._is_admin(event):
            yield event.plain_result("🔒 仅管理员可执行清理。")
            return
        try:
            self._ensure()
            assert self._store is not None
            info = await asyncio.to_thread(self._store.cleanup)
            yield event.plain_result(
                f"🧹 清理完成：删除 {info['deleted']} 张，"
                f"剩余 {info['remaining']} 张 / {info['bytes'] / 1048576:.1f}MB"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 清理失败：{exc!r}")
            yield event.plain_result("❌ 清理失败，请查看日志。")

    @filter.command("画重载", alias={"重载生图"})
    async def reload_cmd(self, event: AstrMessageEvent):
        """管理员：重读配置与自定义风格（不重启 AstrBot）。"""
        if not self._is_admin(event):
            yield event.plain_result("🔒 仅管理员可重载配置。")
            return
        try:
            self._apply_reload()
            styles = len(self._styles.styles) if self._styles else 0
            yield event.plain_result(
                f"✅ 已重载：{styles} 种风格，{len(self._chain)} 个可用服务商。"
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 重载失败：{exc!r}")
            yield event.plain_result("❌ 重载失败，请查看日志。")

    def _style_detail(self, style: Style) -> str:
        lines = [
            f"【{style.name}】id：{style.id}",
            f"分类：{style.category}",
            f"简介：{style.summary}",
        ]
        if style.aliases:
            lines.append("别名：" + "、".join(style.aliases))
        if style.ratio:
            lines.append("默认比例：" + style.ratio)
        if style.prefix:
            lines.append("风格前缀：" + style.prefix)
        if style.suffix:
            lines.append("补充词：" + style.suffix)
        if style.negative:
            lines.append("负面词：" + style.negative)
        return "\n".join(lines)

    # ==================================================================
    # 生命周期钩子
    # ==================================================================

    @filter.on_astrbot_loaded()
    async def _start_tool_worker(self, *args, **kwargs):
        """AstrBot 加载完成后启动常驻工具 worker，避免任务随单次调用被取消。"""
        try:
            self._ensure_tool_workers()
            logger.info("[imggen] 工具后台 worker 已初始化")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 工具后台 worker 初始化失败：{exc!r}")

    # ==================================================================
    # 关键词自动触发
    # ==================================================================

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def auto_trigger(self, event: AstrMessageEvent):
        """消息以“画一张/帮我画/生图……”开头时自动生图。"""
        try:  # 每条消息都确保后台 worker 已就绪，早于工具调用
            self._ensure_tool_workers()
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"[imggen] 工具 worker 预热失败：{exc!r}")
        settings = self.settings
        if not settings.auto_trigger:
            return
        text = self._message_text(event).strip()
        if not text or text.startswith("/"):
            return
        first = re.split(r"\s+", text, maxsplit=1)[0].lower()
        if first in {
            name.lower()
            for name in (
                *COMMAND_NAMES,
                *STYLE_COMMAND_NAMES,
                *STATUS_COMMAND_NAMES,
                *PROVIDER_COMMAND_NAMES,
                *MODEL_COMMAND_NAMES,
            )
        }:
            return
        prefix = next((p for p in settings.trigger_prefixes if text.startswith(p)), "")
        if not prefix:
            return
        rest = strip_prefixes(text, settings.trigger_prefixes)
        if not rest:
            return
        if not self._claim(event):
            return
        # 注意：这里不能用 event.stop_event()。AstrBot 的调度器一旦看到事件已停止，
        # 会在第一个 yield 处直接丢弃后续阶段，导致“正在绘制”发不出去、生成器被挂起，
        # 服务商请求根本不会发出。改为禁止默认 LLM 请求，结果仍走正常发送链路；
        # 插件自己已经发过消息后，AstrBot 也会因 _has_send_oper 跳过默认 LLM。
        try:
            blocker = getattr(event, "should_call_llm", None)
            if callable(blocker):
                # AstrBot 的语义：call_llm=True 表示跳过默认 LLM 请求
                blocker(True)
            else:  # 旧版 AstrBot 无该方法时直接写标记
                setattr(event, "call_llm", True)
        except Exception:  # noqa: BLE001
            pass
        async for result in self._stream(event, rest, trigger=prefix):
            yield result

    # ==================================================================
    # AI 工具
    # ==================================================================

    @llm_tool(name="generate_image")
    async def generate_image_tool(
        self,
        event: AstrMessageEvent,
        prompt: str = "",
        style: str = "auto",
        aspect_ratio: str = "",
        num_images: int = 0,
        negative_prompt: str = "",
        **kwargs,
    ) -> str:
        """根据文字描述生成图片，并把图片直接发送给用户。当用户明确要求画画、作图、配图、生成图片、海报、头像、表情包、壁纸时调用。

        Args:
            prompt(string): 画面描述，写清主体、场景、构图、色彩与氛围，越具体越好。
            style(string): 风格 id 或中文名，例如 anime/二次元、guofeng/国风水墨、photoreal/写实摄影、pixel/像素风；不确定时传 auto。
            aspect_ratio(string): 可选画面比例，例如 16:9、1:1、9:16、3:4；不确定留空。
            num_images(number): 可选生成张数，默认 1，超过上限会被截断。
            negative_prompt(string): 可选独立负面提示词，例如 lowres, bad anatomy, watermark。
        """
        if not self.settings.tool_enabled:
            return "生图工具已被管理员关闭。"

        # 大模型常自造参数名：尽量吸收，而不是让 TypeError 冒出去
        if not prompt:
            prompt = str(
                kwargs.get("description")
                or kwargs.get("text")
                or kwargs.get("描述")
                or ""
            )
        if not style or style == "auto":
            style = str(
                kwargs.get("风格") or kwargs.get("style_name") or style or "auto"
            )
        if not aspect_ratio:
            aspect_ratio = str(
                kwargs.get("ratio") or kwargs.get("size") or kwargs.get("比例") or ""
            )
        if not num_images:
            raw_count = kwargs.get("n") or kwargs.get("count") or kwargs.get("数量")
            try:
                num_images = int(raw_count) if raw_count is not None else 0
            except (TypeError, ValueError):
                num_images = 0
        if not negative_prompt:
            negative_prompt = str(
                kwargs.get("negative")
                or kwargs.get("negative_prompt")
                or kwargs.get("负面")
                or kwargs.get("负面提示词")
                or ""
            )
        if kwargs:
            logger.info(f"[imggen] 工具收到未识别参数，已忽略：{sorted(kwargs.keys())}")

        style = str(style or "auto")
        try:
            count_value = int(num_images) if num_images else 0
        except (TypeError, ValueError):
            count_value = 0

        precheck = self._precheck(event)
        if precheck:
            return precheck

        self._ensure()
        settings = self.settings
        text = sanitize(prompt, settings.max_prompt_chars)
        negative_text = sanitize(str(negative_prompt or ""), 300)
        if not text:
            return "请先给出具体的画面描述。"
        block = self._check_prompt(text)
        if block:
            return block

        book = self._stylebook()
        style_obj: Style | None = None
        if style and style.strip().lower() not in ("auto", "自动", ""):
            style_obj = book.resolve(style)
        if style_obj is None:
            style_obj = book.detect(text)
        if style_obj is None:
            style_obj = book.get(settings.default_style)

        limiter = self._limiter
        if limiter is None:  # 防御性：理论上 _ensure 后一定存在
            return "插件尚未初始化完成，请稍后重试。"
        ratio = parse_ratio(
            aspect_ratio or style_obj.ratio or settings.default_ratio,
            settings.default_ratio,
        )
        count = settings.allowed_images(count_value or None)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if not umo:
            return "生成失败：无法确定当前会话，请重试。"
        user_key = self._user_key(event)
        hint = limiter.precheck(user_key)
        if hint:
            return f"暂时无法生成：{hint}"

        # 工具调用在 AstrBot 侧有约 120 秒超时：这里只做参数校验并立即返回，
        # 真正的生成交给常驻 worker 池，完成后主动把图片发到会话。
        queue = self._ensure_tool_workers()
        job_id = self._new_job_id()
        self._tool_jobs[job_id] = {
            "id": job_id,
            "umo": umo,
            "user_key": user_key,
            "style": style_obj.name,
            "count": count,
            "status": "queued",
            "created_at": time.time(),
            "started_at": None,
            "finished_at": None,
            "error": "",
            "task": None,
        }
        self._prune_jobs()
        queue.put_nowait(
            {
                "job_id": job_id,
                "umo": umo,
                "user_key": user_key,
                "style": style_obj,
                "text": text,
                "ratio": ratio,
                "count": count,
                "negative_text": negative_text,
            }
        )
        logger.info(
            f"[imggen] 工具任务 #{job_id} 已入队：{umo} "
            f"style={style_obj.name} count={count}"
        )
        return (
            f"🎨 任务 #{job_id} 已开始生成 {count} 张"
            f"（风格：{style_obj.name}，比例：{ratio}）。"
            "完成后会直接把图片发到这个会话；发送 "
            f"`/画取消 {job_id}` 可取消。"
        )

    @llm_tool(name="list_image_styles")
    async def list_styles_tool(self, event: AstrMessageEvent, **kwargs) -> str:
        """列出当前可用的生图风格及其 id。当用户询问“有哪些画风/风格”“能画什么风格”，或需要为 generate_image 挑选风格时调用。无参数。"""
        try:
            book = self._stylebook()
            lines = [f"共 {len(book.styles)} 种风格（括号内为 id）："]
            for category, styles in book.grouped().items():
                lines.append(
                    f"【{category}】" + "、".join(f"{s.name}({s.id})" for s in styles)
                )
            return "\n".join(lines)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[imggen] 列风格失败：{exc!r}")
            return f"读取风格失败：{exc}"

    # ==================================================================
    # 生命周期
    # ==================================================================

    async def terminate(self):
        """插件卸载/重载时取消后台任务并关闭 HTTP 会话。"""
        self._stopping = True
        for job in list(self._tool_jobs.values()):
            task = job.get("task")
            if task is not None and not task.done():
                task.cancel()
            if job.get("status") in ("queued", "running"):
                job["status"] = "cancelled"
                job["finished_at"] = time.time()
        workers = [task for task in self._tool_workers if not task.done()]
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._tool_workers.clear()
        queue = self._tool_queue
        if queue is not None:
            while True:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                else:
                    queue.task_done()
        tasks = [task for task in list(self._bg_tasks) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
        session = self._http
        self._http = None
        if session is not None and not getattr(session, "closed", True):
            try:
                await session.close()
            except Exception:  # noqa: BLE001
                pass
