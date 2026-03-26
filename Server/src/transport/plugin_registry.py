"""In-memory registry for connected Unity plugin sessions."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha1
import os

import asyncio

from core.config import config
from models.models import ToolDefinitionModel


def _normalize_project_hash(project_hash: str) -> str:
    return project_hash.strip().lower()


def _normalize_project_path(project_path: str | None) -> str | None:
    if not project_path:
        return None

    normalized = os.path.normpath(project_path).rstrip("/\\")
    if not normalized:
        return None

    return os.path.normcase(normalized)


def build_instance_key(project_hash: str, project_path: str | None) -> str:
    normalized_hash = _normalize_project_hash(project_hash)
    normalized_path = _normalize_project_path(project_path)
    if not normalized_path:
        return normalized_hash

    path_digest = sha1(normalized_path.encode("utf-8")).hexdigest()[:10]
    return f"{normalized_hash}~{path_digest}"


def build_instance_id(project_name: str, project_hash: str, project_path: str | None) -> str:
    return f"{project_name}@{build_instance_key(project_hash, project_path)}"


def extract_instance_key(instance_ref: str | None) -> str | None:
    if not instance_ref:
        return None

    if "@" in instance_ref:
        _, _, suffix = instance_ref.rpartition("@")
        return suffix or None

    return instance_ref


@dataclass(slots=True)
class PluginSession:
    """Represents a single Unity plugin connection."""

    session_id: str
    project_name: str
    project_hash: str
    instance_key: str
    instance_id: str
    unity_version: str
    registered_at: datetime
    connected_at: datetime
    tools: dict[str, ToolDefinitionModel] = field(default_factory=dict)
    project_id: str | None = None
    # Full path to project root (for focus nudging)
    project_path: str | None = None
    user_id: str | None = None  # Associated user id (None for local mode)


class PluginRegistry:
    """Stores active plugin sessions in-memory.

    The registry is optimised for quick lookup by either ``session_id`` or
    ``instance_key`` (which is used as the canonical instance identifier across
    the HTTP command routing stack). The Unity-reported ``project_hash`` is
    preserved for display and hash-prefix targeting, but it is not unique when
    multiple clones or sandboxes of the same project are open.

    In remote-hosted mode, sessions are scoped by (user_id, instance_key)
    composite key.
    to ensure session isolation between users.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, PluginSession] = {}
        # In local mode: instance_key -> session_id
        # In remote mode: (user_id, instance_key) -> session_id
        self._instance_to_session: dict[str, str] = {}
        self._user_instance_to_session: dict[tuple[str, str], str] = {}
        # In local mode: project_hash -> {session_ids}
        # In remote mode: (user_id, project_hash) -> {session_ids}
        self._hash_to_sessions: dict[str, set[str]] = defaultdict(set)
        self._user_hash_to_sessions: dict[tuple[str, str], set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()

    def _remove_session_mappings_locked(self, session: PluginSession) -> None:
        if session.user_id:
            instance_key = (session.user_id, session.instance_key)
            mapped = self._user_instance_to_session.get(instance_key)
            if mapped == session.session_id:
                del self._user_instance_to_session[instance_key]

            hash_key = (session.user_id, session.project_hash)
            session_ids = self._user_hash_to_sessions.get(hash_key)
            if session_ids is not None:
                session_ids.discard(session.session_id)
                if not session_ids:
                    del self._user_hash_to_sessions[hash_key]
            return

        mapped = self._instance_to_session.get(session.instance_key)
        if mapped == session.session_id:
            del self._instance_to_session[session.instance_key]

        session_ids = self._hash_to_sessions.get(session.project_hash)
        if session_ids is not None:
            session_ids.discard(session.session_id)
            if not session_ids:
                del self._hash_to_sessions[session.project_hash]

    async def register(
        self,
        session_id: str,
        project_name: str,
        project_hash: str,
        unity_version: str,
        project_path: str | None = None,
        user_id: str | None = None,
    ) -> tuple[PluginSession, str | None]:
        """Register (or replace) a plugin session.

        If an existing session already claims the same ``project_hash`` (and ``user_id``
        in remote-hosted mode) it will be replaced, ensuring that reconnect scenarios
        always map to the latest WebSocket connection.

        Returns:
            A tuple of (new_session, evicted_session_id). The evicted ID is None
            when no previous session was replaced.
        """
        if config.http_remote_hosted and not user_id:
            raise ValueError("user_id is required in remote-hosted mode")

        async with self._lock:
            now = datetime.now(timezone.utc)
            normalized_hash = _normalize_project_hash(project_hash)
            instance_key = build_instance_key(normalized_hash, project_path)
            instance_id = build_instance_id(
                project_name,
                normalized_hash,
                project_path,
            )
            session = PluginSession(
                session_id=session_id,
                project_name=project_name,
                project_hash=normalized_hash,
                instance_key=instance_key,
                instance_id=instance_id,
                unity_version=unity_version,
                registered_at=now,
                connected_at=now,
                project_path=project_path,
                user_id=user_id,
            )

            # Remove old mapping for this hash if it existed under a different session
            evicted_session_id: str | None = None
            if user_id:
                # Remote-hosted mode: use composite key (user_id, instance_key)
                composite_key = (user_id, instance_key)
                previous_session_id = self._user_instance_to_session.get(
                    composite_key)
                if previous_session_id and previous_session_id != session_id:
                    previous_session = self._sessions.pop(previous_session_id, None)
                    if previous_session:
                        self._remove_session_mappings_locked(previous_session)
                    evicted_session_id = previous_session_id
                self._user_instance_to_session[composite_key] = session_id
                self._user_hash_to_sessions[(user_id, normalized_hash)].add(session_id)
            else:
                # Local mode: use instance_key only
                previous_session_id = self._instance_to_session.get(instance_key)
                if previous_session_id and previous_session_id != session_id:
                    previous_session = self._sessions.pop(previous_session_id, None)
                    if previous_session:
                        self._remove_session_mappings_locked(previous_session)
                    evicted_session_id = previous_session_id
                self._instance_to_session[instance_key] = session_id
                self._hash_to_sessions[normalized_hash].add(session_id)

            self._sessions[session_id] = session
            return session, evicted_session_id

    async def touch(self, session_id: str) -> None:
        """Update the ``connected_at`` timestamp when a heartbeat is received."""

        async with self._lock:
            session = self._sessions.get(session_id)
            if session:
                session.connected_at = datetime.now(timezone.utc)

    async def unregister(self, session_id: str) -> None:
        """Remove a plugin session from the registry."""

        async with self._lock:
            session = self._sessions.pop(session_id, None)
            if session:
                self._remove_session_mappings_locked(session)

    async def register_tools_for_session(self, session_id: str, tools: list[ToolDefinitionModel]) -> None:
        """Register tools for a specific session."""
        async with self._lock:
            session = self._sessions.get(session_id)
            if session:
                # Replace existing tools or merge? Usually replace for "set state".
                # We will replace the dict but keep the field.
                session.tools.clear()
                for tool in tools:
                    session.tools[tool.name] = tool

    async def get_session(self, session_id: str) -> PluginSession | None:
        """Fetch a session by its ``session_id``."""

        async with self._lock:
            return self._sessions.get(session_id)

    async def get_session_id_by_instance(self, instance_ref: str, user_id: str | None = None) -> str | None:
        """Resolve an exact instance id or instance key to a session id."""

        instance_key = extract_instance_key(instance_ref)
        if not instance_key:
            return None

        if user_id:
            async with self._lock:
                return self._user_instance_to_session.get((user_id, instance_key))

        async with self._lock:
            return self._instance_to_session.get(instance_key)

    async def get_session_ids_by_hash(self, project_hash: str, user_id: str | None = None) -> list[str]:
        """Resolve a Unity ``project_hash`` to all matching session ids."""

        normalized_hash = _normalize_project_hash(project_hash)

        if user_id:
            async with self._lock:
                session_ids = self._user_hash_to_sessions.get((user_id, normalized_hash), set())
                return sorted(session_ids)

        async with self._lock:
            session_ids = self._hash_to_sessions.get(normalized_hash, set())
            return sorted(session_ids)

    async def get_session_id_by_hash(self, project_hash: str, user_id: str | None = None) -> str | None:
        """Resolve a ``project_hash`` to a session id when it is unambiguous."""

        session_ids = await self.get_session_ids_by_hash(project_hash, user_id=user_id)
        if len(session_ids) == 1:
            return session_ids[0]

        return None

    async def list_sessions(self, user_id: str | None = None) -> dict[str, PluginSession]:
        """Return a shallow copy of sessions.

        Args:
            user_id: If provided, only return sessions for this user (remote-hosted mode).
                     If None, return all sessions (local mode only).

        Raises:
            ValueError: If ``user_id`` is None while running in remote-hosted mode.
                        This prevents accidentally leaking sessions across users.
        """
        if user_id is None and config.http_remote_hosted:
            raise ValueError(
                "list_sessions requires user_id in remote-hosted mode"
            )

        async with self._lock:
            if user_id is None:
                return dict(self._sessions)
            else:
                return {
                    sid: session
                    for sid, session in self._sessions.items()
                    if session.user_id == user_id
                }

__all__ = [
    "PluginRegistry",
    "PluginSession",
    "build_instance_id",
    "build_instance_key",
    "extract_instance_key",
]
