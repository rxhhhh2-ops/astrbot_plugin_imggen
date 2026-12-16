# -*- coding: utf-8 -*-
"""模型目录：多个提供商，每个提供商挂多个模型，汇总成一个可选模型列表。

数据保存在插件数据目录 ``providers.json``（v2）::

    {
      "version": 2,
      "active": "p_1a2b3c4d::gpt-image-1",
      "providers": [
        {
          "id": "p_1a2b3c4d",
          "name": "OpenAI 官方",
          "kind": "openai",
          "api_key": "sk-...",
          "base_url": "",
          "quality": "auto",
          "models": ["gpt-image-1", "dall-e-3"]
        }
      ],
      "user_prefs": {}
    }

模型 uid 为 ``<provider_id>::<model>``。全局当前模型存于 ``active``；
聊天里每个用户可以有自己的模型偏好 ``user_prefs``，未设置时跟随全局。
"""

from __future__ import annotations

import json
import os
import re
import secrets
from pathlib import Path

from astrbot.api import logger

from .config import DEFAULT_MODELS, PROVIDER_KINDS, ProviderProfile

_VERSION = 2
DEFAULT_PROVIDER_ID = "default"
_MODEL_SPLIT = "::"
_MAX_MODELS = 80


class CatalogError(Exception):
    """模型目录操作失败，消息可直接展示给用户。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _clean_name(value: object, limit: int = 40) -> str:
    return " ".join(str(value or "").split())[:limit]


def _clean_models(models: object) -> list[str]:
    result: list[str] = []
    if isinstance(models, str):
        items = re.split(r"[\n,，;；]+", models)
    elif isinstance(models, (list, tuple)):
        items = list(models)
    else:
        items = []
    for item in items:
        text = str(item or "").strip()[:200]
        if text and text not in result:
            result.append(text)
        if len(result) >= _MAX_MODELS:
            break
    return result


def _uid(provider_id: str, model: str) -> str:
    return f"{provider_id}{_MODEL_SPLIT}{model}"


class ProviderCatalog:
    """多提供商 / 多模型目录 + 全局与用户当前模型。"""

    def __init__(
        self,
        path: str | Path,
        seed_primary: ProviderProfile | None = None,
    ):
        self.path = Path(path)
        self.providers: list[dict] = []
        self.active_uid = ""
        self.user_prefs: dict[str, str] = {}
        self._load(seed_primary)

    # ---------- 基础工具 ----------

    @staticmethod
    def uid(provider_id: str, model: str) -> str:
        return _uid(provider_id, model)

    @staticmethod
    def split_uid(uid: str) -> tuple[str, str] | None:
        provider_id, sep, model = str(uid or "").partition(_MODEL_SPLIT)
        if not sep or not provider_id or not model:
            return None
        return provider_id, model

    def _find(self, provider_id: str) -> dict | None:
        for item in self.providers:
            if item["id"] == provider_id:
                return item
        return None

    def _all_uids(self) -> list[str]:
        return [
            _uid(item["id"], model)
            for item in self.providers
            for model in item["models"]
        ]

    def _validate_uid(self, uid: str) -> tuple[dict, str] | None:
        parts = self.split_uid(uid)
        if not parts:
            return None
        provider_id, model = parts
        provider = self._find(provider_id)
        if provider is None or model not in provider["models"]:
            return None
        return provider, model

    def _repair_state(self) -> None:
        """确保 active / user_prefs 指向存在的模型。"""
        uids = self._all_uids()
        if not uids:
            self.active_uid = ""
            self.user_prefs = {}
            return
        if self.active_uid not in uids:
            self.active_uid = uids[0]
        valid = set(uids)
        self.user_prefs = {
            str(user): uid for user, uid in self.user_prefs.items() if uid in valid
        }

    # ---------- 加载 / 迁移 ----------

    def _load(self, seed_primary: ProviderProfile | None) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raw = None
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 读取模型目录失败，重新初始化：{exc!r}")
            raw = None
        if isinstance(raw, dict) and isinstance(raw.get("providers"), list):
            self._load_v2(raw)
            if self.providers:
                return
        elif isinstance(raw, dict) and isinstance(raw.get("profiles"), dict):
            if self._migrate_v1(raw, seed_primary):
                self._save()
                return
        self._seed_from_config(seed_primary)
        self._save()

    def _load_v2(self, raw: dict) -> None:
        providers: list[dict] = []
        seen_ids: set[str] = set()
        for item in raw.get("providers") or []:
            if not isinstance(item, dict):
                continue
            provider_id = str(item.get("id") or "").strip()
            kind = str(item.get("kind") or "").lower()
            name = _clean_name(item.get("name"), 60)
            models = _clean_models(item.get("models"))
            if not provider_id or provider_id in seen_ids or kind not in PROVIDER_KINDS:
                continue
            if not name or not models:
                continue
            seen_ids.add(provider_id)
            providers.append(
                {
                    "id": provider_id,
                    "name": name,
                    "kind": kind,
                    "api_key": str(item.get("api_key") or ""),
                    "base_url": str(item.get("base_url") or "").strip(),
                    "quality": str(item.get("quality") or "auto").strip() or "auto",
                    "models": models,
                }
            )
        self.providers = providers
        self.active_uid = str(raw.get("active") or "")
        prefs = raw.get("user_prefs")
        if isinstance(prefs, dict):
            self.user_prefs = {
                str(k): str(v) for k, v in prefs.items() if isinstance(v, str)
            }
        self._repair_state()

    def _seed_from_config(self, seed_primary: ProviderProfile | None) -> None:
        provider = seed_primary or ProviderProfile()
        kind = provider.kind if provider.kind in PROVIDER_KINDS else "openai"
        model = provider.model or DEFAULT_MODELS.get(kind, "")
        self.providers = [
            {
                "id": DEFAULT_PROVIDER_ID,
                "name": "默认提供商",
                "kind": kind,
                "api_key": provider.api_key,
                "base_url": provider.base_url,
                "quality": provider.quality or "auto",
                "models": [model] if model else [],
            }
        ]
        self.providers = [p for p in self.providers if p["models"]]
        if not self.providers:
            self.providers = [
                {
                    "id": DEFAULT_PROVIDER_ID,
                    "name": "默认提供商",
                    "kind": kind,
                    "api_key": provider.api_key,
                    "base_url": provider.base_url,
                    "quality": provider.quality or "auto",
                    "models": [DEFAULT_MODELS.get(kind, "mock-1")],
                }
            ]
        self.active_uid = _uid(self.providers[0]["id"], self.providers[0]["models"][0])
        self.user_prefs = {}

    def _migrate_v1(self, raw: dict, seed_primary: ProviderProfile | None) -> bool:
        """把 v1 的单模型线路合并成 v2 的“提供商 + 多模型”。"""
        profiles = raw.get("profiles") or {}
        groups: dict[tuple, dict] = {}
        profile_to_group: dict[str, tuple] = {}
        for pid, item in profiles.items():
            if not isinstance(item, dict):
                continue
            kind = str(item.get("kind") or "").lower()
            if kind not in PROVIDER_KINDS:
                continue
            name = _clean_name(item.get("name"), 60) or "未命名提供商"
            key = (
                kind,
                str(item.get("base_url") or "").strip(),
                str(item.get("api_key") or ""),
                str(item.get("quality") or "auto").strip() or "auto",
            )
            entry = groups.get(key)
            if entry is None:
                entry = {
                    "id": "p_" + secrets.token_hex(4),
                    "name": name,
                    "kind": kind,
                    "api_key": key[2],
                    "base_url": key[1],
                    "quality": key[3],
                    "models": [],
                }
                groups[key] = entry
            model = str(item.get("model") or "").strip() or DEFAULT_MODELS.get(kind, "")
            if model and model not in entry["models"]:
                entry["models"].append(model)
            profile_to_group[str(pid)] = key
        providers = [entry for entry in groups.values() if entry["models"]]
        if not providers:
            return False
        old_active = str(raw.get("active") or "default")
        active_uid = ""
        if old_active in profile_to_group:
            entry = groups[profile_to_group[old_active]]
            item = profiles.get(old_active, {})
            model = str(item.get("model") or "").strip() or DEFAULT_MODELS.get(
                entry["kind"], ""
            )
            if model in entry["models"]:
                active_uid = _uid(entry["id"], model)
        if old_active == "default" and seed_primary is not None:
            seed_kind = seed_primary.kind
            seed_model = seed_primary.model or DEFAULT_MODELS.get(seed_kind, "")
            if seed_kind in PROVIDER_KINDS and seed_model:
                seed_provider = {
                    "id": DEFAULT_PROVIDER_ID,
                    "name": "默认（跟随插件配置）",
                    "kind": seed_kind,
                    "api_key": seed_primary.api_key,
                    "base_url": seed_primary.base_url,
                    "quality": seed_primary.quality or "auto",
                    "models": [seed_model],
                }
                providers.insert(0, seed_provider)
                active_uid = _uid(seed_provider["id"], seed_model)
        self.providers = providers
        self.active_uid = active_uid
        self.user_prefs = {}
        self._repair_state()
        return True

    def _save(self) -> None:
        payload = {
            "version": _VERSION,
            "active": self.active_uid,
            "providers": self.providers,
            "user_prefs": self.user_prefs,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 保存模型目录失败：{exc!r}")
            raise CatalogError("保存模型目录失败，请查看 AstrBot 日志") from None

    # ---------- 查询 ----------

    def providers_summary(self) -> list[dict]:
        """提供商列表（不含密钥明文）。"""
        return [
            {
                "id": item["id"],
                "name": item["name"],
                "kind": item["kind"],
                "base_url": item["base_url"],
                "quality": item["quality"],
                "models": list(item["models"]),
                "model_count": len(item["models"]),
                "has_key": bool(item["api_key"]),
            }
            for item in self.providers
        ]

    def provider_edit_data(self, provider_id: str) -> dict | None:
        item = self._find(provider_id)
        if item is None:
            return None
        return {
            "id": item["id"],
            "name": item["name"],
            "kind": item["kind"],
            "api_key": item["api_key"],
            "base_url": item["base_url"],
            "quality": item["quality"],
            "models": list(item["models"]),
        }

    def all_models(self) -> list[dict]:
        """所有提供商的模型汇总成一个大列表。"""
        rows: list[dict] = []
        for provider in self.providers:
            for model in provider["models"]:
                rows.append(
                    {
                        "uid": _uid(provider["id"], model),
                        "provider_id": provider["id"],
                        "provider_name": provider["name"],
                        "kind": provider["kind"],
                        "model": model,
                        "base_url": provider["base_url"],
                        "quality": provider["quality"],
                        "has_key": bool(provider["api_key"]),
                    }
                )
        return rows

    def active_model(self) -> dict | None:
        return self.model_info(self.active_uid)

    def find_models(self, query: str) -> list[dict]:
        """按 uid / 提供商名/模型名 / 模型名查找模型，返回候选列表。"""
        text = str(query or "").strip()
        if not text:
            return []
        rows = self.all_models()
        lowered = text.casefold()
        exact = [row for row in rows if row["uid"].casefold() == lowered]
        if exact:
            return exact
        # 提供商/模型、提供商 id/模型、提供商 模型
        for sep in ("/", "::", " "):
            if sep in text:
                left, right = text.rsplit(sep, 1)
                left_l = left.strip().casefold()
                right_l = right.strip().casefold()
                matched = [
                    row
                    for row in rows
                    if row["model"].casefold() == right_l
                    and (
                        row["provider_name"].casefold() == left_l
                        or row["provider_id"].casefold() == left_l
                    )
                ]
                if matched:
                    return matched
        name_matched = [row for row in rows if row["model"].casefold() == lowered]
        if name_matched:
            return name_matched
        return [
            row
            for row in rows
            if lowered in row["model"].casefold()
            or lowered in row["provider_name"].casefold()
        ]

    def model_info(self, uid: str) -> dict | None:
        parts = self._validate_uid(str(uid or ""))
        if parts is None:
            return None
        provider, model = parts
        return {
            "uid": _uid(provider["id"], model),
            "provider_id": provider["id"],
            "provider_name": provider["name"],
            "kind": provider["kind"],
            "model": model,
            "base_url": provider["base_url"],
            "quality": provider["quality"],
            "has_key": bool(provider["api_key"]),
        }

    def resolve(self, uid: str) -> tuple[ProviderProfile, dict] | None:
        parts = self._validate_uid(str(uid or ""))
        if parts is None:
            return None
        provider, model = parts
        profile = ProviderProfile(
            kind=provider["kind"],
            api_key=provider["api_key"],
            base_url=provider["base_url"],
            model=model,
            quality=provider["quality"],
        )
        return profile, self.model_info(uid) or {}

    def user_uid(self, user_key: str) -> str:
        uid = self.user_prefs.get(user_key)
        if uid and self._validate_uid(uid):
            return uid
        return self.active_uid

    def user_model(self, user_key: str) -> dict | None:
        return self.model_info(self.user_uid(user_key))

    # ---------- 修改 ----------

    def set_active(self, uid: str) -> None:
        if self._validate_uid(uid) is None:
            raise CatalogError("模型不存在，请刷新列表后重试")
        self.active_uid = uid
        self._save()

    def set_user_model(self, user_key: str, uid: str) -> None:
        if self._validate_uid(uid) is None:
            raise CatalogError("模型不存在，请刷新列表后重试")
        self.user_prefs[str(user_key)] = uid
        if len(self.user_prefs) > 2000:
            for key in list(self.user_prefs)[: len(self.user_prefs) - 2000]:
                self.user_prefs.pop(key, None)
        self._save()

    def clear_user_model(self, user_key: str) -> None:
        if str(user_key) in self.user_prefs:
            self.user_prefs.pop(str(user_key), None)
            self._save()

    @staticmethod
    def _validate_provider_fields(
        name: str,
        kind: str,
        base_url: str,
        models: object,
        quality: str,
    ) -> tuple[str, str, str, list[str], str]:
        clean_name = _clean_name(name, 60)
        if not clean_name:
            raise CatalogError("提供商名称不能为空")
        clean_kind = str(kind or "").lower()
        if clean_kind not in PROVIDER_KINDS:
            raise CatalogError(f"不支持的服务商类型：{clean_kind or '空'}")
        clean_base = str(base_url or "").strip()[:500]
        if clean_base and not clean_base.lower().startswith(("http://", "https://")):
            raise CatalogError("接口地址必须以 http:// 或 https:// 开头")
        clean_models = _clean_models(models)
        if not clean_models:
            raise CatalogError("至少填写一个模型")
        clean_quality = str(quality or "auto").strip().lower() or "auto"
        return clean_name, clean_kind, clean_base, clean_models, clean_quality

    def add_provider(
        self,
        *,
        name: str,
        kind: str,
        base_url: str,
        api_key: str,
        quality: str,
        models: object,
    ) -> str:
        clean_name, clean_kind, clean_base, clean_models, clean_quality = (
            self._validate_provider_fields(
                name, kind, base_url, _clean_models(models), quality
            )
        )
        if any(
            item["name"].casefold() == clean_name.casefold() for item in self.providers
        ):
            raise CatalogError(f"提供商「{clean_name}」已存在")
        provider_id = "p_" + secrets.token_hex(4)
        self.providers.append(
            {
                "id": provider_id,
                "name": clean_name,
                "kind": clean_kind,
                "api_key": str(api_key or ""),
                "base_url": clean_base,
                "quality": clean_quality,
                "models": clean_models,
            }
        )
        if not self.active_uid:
            self.active_uid = _uid(provider_id, clean_models[0])
        self._repair_state()
        self._save()
        return provider_id

    def update_provider(
        self,
        provider_id: str,
        *,
        name: str,
        kind: str,
        base_url: str,
        api_key: str | None,
        quality: str,
        models: object,
    ) -> None:
        item = self._find(str(provider_id))
        if item is None:
            raise CatalogError("提供商不存在，请刷新后重试")
        clean_name, clean_kind, clean_base, clean_models, clean_quality = (
            self._validate_provider_fields(
                name, kind, base_url, _clean_models(models), quality
            )
        )
        if any(
            other is not item and other["name"].casefold() == clean_name.casefold()
            for other in self.providers
        ):
            raise CatalogError(f"提供商「{clean_name}」已存在")
        active_parts = self.split_uid(self.active_uid)
        was_active_provider = active_parts[0] if active_parts else ""
        item.update(
            {
                "name": clean_name,
                "kind": clean_kind,
                "base_url": clean_base,
                "quality": clean_quality,
                "models": clean_models,
            }
        )
        if api_key is not None:
            item["api_key"] = str(api_key)
        if (
            was_active_provider == item["id"]
            and self._validate_uid(self.active_uid) is None
            and clean_models
        ):
            self.active_uid = _uid(item["id"], clean_models[0])
        self._repair_state()
        self._save()

    def delete_provider(self, provider_id: str) -> None:
        item = self._find(str(provider_id))
        if item is None:
            raise CatalogError("提供商不存在，请刷新后重试")
        if len(self.providers) <= 1:
            raise CatalogError("至少保留一个模型提供商")
        self.providers = [p for p in self.providers if p is not item]
        self._repair_state()
        self._save()
