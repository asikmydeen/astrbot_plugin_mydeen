"""Family member registry — JSON file on the plugin's persistent data dir.

Stores: { "<platform_user_id>": {"name": str, "role": str, "bio": str} }

Platform user ID is whatever AstrBot uses for the sender — for Telegram this is
the Telegram user ID (string). Using the raw platform sender_id keeps this
portable across QQ/Discord/etc. if AstrBot is wired to more platforms later.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from threading import RLock
from typing import Any

from astrbot.api import logger

VALID_ROLES = {"owner", "parent", "child"}


class FamilyStore:
    def __init__(self, data_dir: Path) -> None:
        self._data_dir = Path(data_dir)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._path = self._data_dir / "family_members.json"
        self._lock = RLock()
        self._members: dict[str, dict[str, Any]] = {}
        self._load()
        self._seed_from_env()

    def _load(self) -> None:
        if not self._path.exists():
            self._members = {}
            return
        try:
            self._members = json.loads(self._path.read_text())
        except Exception as exc:
            logger.error(f"[mydeen] failed to load family_members.json: {exc}")
            self._members = {}

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._members, indent=2, ensure_ascii=False))
        tmp.replace(self._path)

    def _seed_from_env(self) -> None:
        """Seed from MYDEEN_FAMILY_CONFIG env var if disk is empty.

        Shape: {"12345": {"name": "Nikkath", "role": "parent", "bio": "..."}, ...}
        Also always seeds the owner if MYDEEN_OWNER_ID is set.
        """
        raw = os.environ.get("MYDEEN_FAMILY_CONFIG", "").strip()
        if raw and not self._members:
            try:
                seed = json.loads(raw)
                if isinstance(seed, dict):
                    self._members.update(seed)
                    self._save()
                    logger.info(f"[mydeen] seeded {len(seed)} members from MYDEEN_FAMILY_CONFIG")
            except Exception as exc:
                logger.error(f"[mydeen] failed to parse MYDEEN_FAMILY_CONFIG: {exc}")

        owner_id = os.environ.get("MYDEEN_OWNER_ID", "").strip()
        if owner_id and owner_id not in self._members:
            self._members[owner_id] = {"name": "Asik", "role": "owner", "bio": ""}
            self._save()
            logger.info(f"[mydeen] seeded owner Asik with id {owner_id}")

    def get(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            m = self._members.get(str(user_id))
            return dict(m) if m else None

    def all(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._members.items()}

    def upsert(self, user_id: str, name: str, role: str, bio: str = "") -> None:
        role = role.lower()
        if role not in VALID_ROLES:
            raise ValueError(f"role must be one of {VALID_ROLES}, got {role!r}")
        with self._lock:
            existing = self._members.get(str(user_id), {})
            existing.update({"name": name, "role": role, "bio": bio or existing.get("bio", "")})
            self._members[str(user_id)] = existing
            self._save()

    def set_bio(self, name: str, bio: str) -> bool:
        """Update bio by member name (case-insensitive). Returns True if found."""
        name_lc = name.lower()
        with self._lock:
            for m in self._members.values():
                if m.get("name", "").lower() == name_lc:
                    m["bio"] = bio
                    self._save()
                    return True
        return False

    def remove(self, user_id: str) -> bool:
        with self._lock:
            if str(user_id) in self._members:
                del self._members[str(user_id)]
                self._save()
                return True
        return False

    def owner_id(self) -> str | None:
        with self._lock:
            for uid, m in self._members.items():
                if m.get("role") == "owner":
                    return uid
        return None

    def others(self, exclude_user_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"user_id": uid, **m}
                for uid, m in self._members.items()
                if uid != str(exclude_user_id)
            ]
