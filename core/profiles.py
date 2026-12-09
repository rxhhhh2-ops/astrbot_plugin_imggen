# -*- coding: utf-8 -*-
"""多服务商线路存储：命名配置 + 当前线路，支持 WebUI 与聊天命令切换。

``providers.json`` 保存在插件数据目录，结构::

    {
      "version": 1,
      "active": "default",
      "profiles": {
        "p_1a2b3c4d": {
          "name": "OpenAI 官方",
          "kind": "openai",
          "api_key": "sk-...",
          "base_url": "",
          "model": "gpt-image-1",
          "quality": "auto"
        }
      }
    }

保留线路 ``default`` 不写入文件，始终映射到 AstrBot 插件配置里的主服务商，
这样不建自定义线路时行为与旧版完全一致。
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from astrbot.api import logger

from .config import PROVIDER_KINDS, ProviderProfile

DEFAULT_PROFILE_ID = "default"
DEFAULT_PROFILE_NAME = "默认（跟随插件配置）"
MAX_PROFILE_NAME = 40


class ProfileStoreError(Exception):
    """线路操作失败，消息可直接展示给用户。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _clean_name(value: object) -> str:
    return " ".join(str(value or "").split())[:MAX_PROFILE_NAME]


class ProviderProfileStore:
    """命名服务商线路的加载、保存与切换。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.active_id = DEFAULT_PROFILE_ID
        self._profiles: dict[str, dict] = {}
        self._load()

    # ---------- 读写 ----------

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 读取服务商线路失败：{exc!r}")
            return
        if not isinstance(data, dict):
            return
        raw = data.get("profiles")
        if isinstance(raw, dict):
            for profile_id, item in raw.items():
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("kind") or "").lower()
                if kind not in PROVIDER_KINDS:
                    continue
                name = _clean_name(item.get("name"))
                if not name:
                    continue
                self._profiles[str(profile_id)] = {
                    "name": name,
                    "kind": kind,
                    "api_key": str(item.get("api_key") or ""),
                    "base_url": str(item.get("base_url") or "").strip(),
                    "model": str(item.get("model") or "").strip(),
                    "quality": str(item.get("quality") or "auto").strip() or "auto",
                }
        active = str(data.get("active") or DEFAULT_PROFILE_ID)
        if active == DEFAULT_PROFILE_ID or active in self._profiles:
            self.active_id = active

    def _save(self) -> None:
        payload = {
            "version": 1,
            "active": self.active_id,
            "profiles": self._profiles,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            try:
                os.chmod(tmp, 0o600)  # Windows 上无效果，Linux 上收紧密钥文件权限
            except OSError:
                pass
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[imggen] 保存服务商线路失败：{exc!r}")
            raise ProfileStoreError("保存服务商线路失败，请查看 AstrBot 日志") from None

    # ---------- 查询 ----------

    def summaries(self, config_primary: ProviderProfile) -> list[dict]:
        """给界面/命令用的线路列表；不返回密钥明文。"""
        rows = [
            {
                "id": DEFAULT_PROFILE_ID,
                "name": DEFAULT_PROFILE_NAME,
                "kind": config_primary.kind,
                "model": config_primary.resolved_model(),
                "base_url": config_primary.resolved_base_url(),
                "quality": config_primary.quality or "auto",
                "has_key": bool(config_primary.api_key),
                "builtin": True,
                "active": self.active_id == DEFAULT_PROFILE_ID,
            }
        ]
        for profile_id, item in self._profiles.items():
            rows.append(
                {
                    "id": profile_id,
                    "name": item["name"],
                    "kind": item["kind"],
                    "model": item["model"] or "",
                    "base_url": item["base_url"],
                    "quality": item["quality"],
                    "has_key": bool(item["api_key"]),
                    "builtin": False,
                    "active": self.active_id == profile_id,
                }
            )
        return rows

    def active_profile(self, config_primary: ProviderProfile) -> ProviderProfile:
        if self.active_id == DEFAULT_PROFILE_ID:
            return config_primary
        item = self._profiles.get(self.active_id)
        if item is None:
            self.active_id = DEFAULT_PROFILE_ID
            return config_primary
        return self._make_profile(item)

    def get(self, profile_id: str) -> ProviderProfile | None:
        if profile_id == DEFAULT_PROFILE_ID:
            return None
        item = self._profiles.get(str(profile_id))
        return self._make_profile(item) if item else None

    def find_by_name(self, value: str) -> str | None:
        """按 id 或显示名查找线路；默认线路返回 default。"""
        text = _clean_name(value)
        if not text:
            return None
        if text.lower() in ("default", "默认", DEFAULT_PROFILE_NAME):
            return DEFAULT_PROFILE_ID
        for profile_id, item in self._profiles.items():
            if item["name"].casefold() == text.casefold():
                return profile_id
        if text in self._profiles:
            return text
        return None

    @staticmethod
    def _make_profile(item: dict) -> ProviderProfile:
        return ProviderProfile(
            kind=item["kind"],
            api_key=item["api_key"],
            base_url=item["base_url"],
            model=item["model"],
            quality=item["quality"],
        )

    # ---------- 修改 ----------

    def set_active(self, profile_id: str) -> None:
        target = str(profile_id or "")
        if target != DEFAULT_PROFILE_ID and target not in self._profiles:
            raise ProfileStoreError("线路不存在，请刷新后重试")
        self.active_id = target
        self._save()

    def create(self, name: str, profile: ProviderProfile) -> str:
        clean = _clean_name(name)
        if not clean:
            raise ProfileStoreError("线路名称不能为空")
        if clean.casefold() == DEFAULT_PROFILE_NAME.casefold():
            raise ProfileStoreError("该名称是内置线路，请换一个名称")
        if any(
            item["name"].casefold() == clean.casefold()
            for item in self._profiles.values()
        ):
            raise ProfileStoreError(f"线路「{clean}」已存在")
        profile_id = "p_" + secrets.token_hex(4)
        self._profiles[profile_id] = {
            "name": clean,
            "kind": profile.kind,
            "api_key": profile.api_key,
            "base_url": profile.base_url,
            "model": profile.model,
            "quality": profile.quality or "auto",
        }
        self.active_id = profile_id
        self._save()
        return profile_id

    def update(self, profile_id: str, profile: ProviderProfile) -> None:
        if profile_id == DEFAULT_PROFILE_ID:
            raise ProfileStoreError("默认线路不能在这里修改，请直接保存插件配置")
        item = self._profiles.get(str(profile_id))
        if item is None:
            raise ProfileStoreError("线路不存在，请刷新后重试")
        item.update(
            {
                "kind": profile.kind,
                "api_key": profile.api_key,
                "base_url": profile.base_url,
                "model": profile.model,
                "quality": profile.quality or "auto",
            }
        )
        self._save()

    def delete(self, profile_id: str) -> None:
        if profile_id == DEFAULT_PROFILE_ID:
            raise ProfileStoreError("内置默认线路不能删除")
        if str(profile_id) not in self._profiles:
            raise ProfileStoreError("线路不存在，请刷新后重试")
        self._profiles.pop(str(profile_id), None)
        if self.active_id == profile_id:
            self.active_id = DEFAULT_PROFILE_ID
        self._save()
