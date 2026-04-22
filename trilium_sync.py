"""Trilium Notes integration — capture + search + bi-directional sync.

Three responsibilities, mirroring the original telegram-bot:

  1. capture_to_trilium  (telegram-bot/main.py:828-906):
     Fire-and-forget after each LLM response. Uses a small/fast LLM to
     extract {title, category, tags, summary} from the exchange, then
     creates an HTML note in the right category folder and tags it with
     the speaker's name.

  2. search_trilium  (telegram-bot/main.py:909-946):
     Exposed as an llm_tool so the agent can call it alongside the MCP
     tool set. Returns up to 8 matching notes, HTML-stripped, trimmed.

  3. sync_trilium_to_memory  (telegram-bot/main.py:1040-1122):
     Background task every 5 min. Pulls Trilium notes that are NOT tagged
     #source=bot (i.e., manually created by the user), pushes them into
     memory-mcp via memory_save, then tags them #source=bot so they don't
     sync twice.

Category folder IDs are copied verbatim from the original bot. Trilium
skip-ids likewise match.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.parse
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

from astrbot.api import logger
from astrbot.api.event import filter as astr_filter
from astrbot.api.star import Context, Star

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.provider import LLMResponse


TRILIUM_CATEGORIES = {
    "Health":       "vgQn7BdexO1t",
    "Finance":      "n6sAxuKjONOC",
    "Tech & Tasks": "8e4oYpUWkNLQ",
    "Research":     "Q8GW15P10WwQ",
    "Calendar":     "Ml8RvSPtARl2",
    "People":       "BvGlNkSSwgYY",
    "General":      "zaxxgv046zG7",
}

TRILIUM_SKIP_IDS = {
    "root", "Q6dPNqE5UzJn",
    "vgQn7BdexO1t", "n6sAxuKjONOC", "8e4oYpUWkNLQ",
    "Q8GW15P10WwQ", "Ml8RvSPtARl2", "BvGlNkSSwgYY", "zaxxgv046zG7",
}


class TriliumClient:
    """Thin ETAPI client with token caching + retry-once on 401."""

    def __init__(self) -> None:
        self._url = os.environ.get("TRILIUM_URL", "https://brain.asikmydeen.com").rstrip("/")
        self._password = os.environ.get("TRILIUM_PASSWORD", "")
        self._token: str | None = None
        self._http = httpx.AsyncClient(timeout=15.0)
        self._last_sync_iso: str = ""

    async def close(self) -> None:
        await self._http.aclose()

    @property
    def enabled(self) -> bool:
        return bool(self._password)

    async def auth(self) -> str | None:
        if self._token:
            return self._token
        if not self._password:
            return None
        try:
            r = await self._http.post(
                f"{self._url}/etapi/auth/login",
                json={"password": self._password},
                timeout=8.0,
            )
            if r.status_code == 201:
                self._token = r.json().get("authToken")
                return self._token
            logger.warning(f"[mydeen/trilium] auth returned {r.status_code}")
        except Exception as exc:
            logger.debug(f"[mydeen/trilium] auth error: {exc}")
        return None

    def invalidate(self) -> None:
        self._token = None

    async def create_note(
        self,
        parent_id: str,
        title: str,
        content: str,
        tags: list[str],
    ) -> str | None:
        """Create a note and tag it. Returns noteId, or None on failure."""
        for attempt in range(2):
            token = await self.auth()
            if not token:
                return None
            try:
                r = await self._http.post(
                    f"{self._url}/etapi/create-note",
                    headers={"Authorization": token},
                    json={
                        "parentNoteId": parent_id,
                        "title": title,
                        "type": "text",
                        "content": content,
                    },
                    timeout=10.0,
                )
                if r.status_code == 401 and attempt == 0:
                    self.invalidate()
                    continue
                if r.status_code not in (200, 201):
                    logger.warning(f"[mydeen/trilium] create-note {r.status_code}: {r.text[:120]}")
                    return None
                note_id = r.json().get("note", {}).get("noteId")
                if note_id and tags:
                    await asyncio.gather(
                        *[self._add_label(note_id, "tag", t, token) for t in tags],
                        return_exceptions=True,
                    )
                return note_id
            except Exception as exc:
                logger.debug(f"[mydeen/trilium] create_note error: {exc}")
                return None
        return None

    async def _add_label(self, note_id: str, name: str, value: str, token: str) -> None:
        try:
            await self._http.post(
                f"{self._url}/etapi/attributes",
                headers={"Authorization": token},
                json={"noteId": note_id, "type": "label", "name": name, "value": value},
                timeout=5.0,
            )
        except Exception as exc:
            logger.debug(f"[mydeen/trilium] add_label({name}={value}) error: {exc}")

    async def search(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        token = await self.auth()
        if not token:
            return []
        try:
            encoded = urllib.parse.quote(query)
            r = await self._http.get(
                f"{self._url}/etapi/notes?search={encoded}&limit={limit}",
                headers={"Authorization": token},
                timeout=12.0,
            )
            results = r.json().get("results", [])
            return [n for n in results if n.get("noteId") not in TRILIUM_SKIP_IDS]
        except Exception as exc:
            logger.debug(f"[mydeen/trilium] search error: {exc}")
            return []

    async def get_content(self, note_id: str) -> str:
        token = await self.auth()
        if not token:
            return ""
        try:
            r = await self._http.get(
                f"{self._url}/etapi/notes/{note_id}/content",
                headers={"Authorization": token},
                timeout=5.0,
            )
            if r.status_code != 200:
                return ""
            text = re.sub(r"<[^>]+>", " ", r.text)
            return re.sub(r"\s+", " ", text).strip()
        except Exception as exc:
            logger.debug(f"[mydeen/trilium] get_content error: {exc}")
            return ""

    async def get_meta(self, note_id: str) -> dict[str, Any] | None:
        token = await self.auth()
        if not token:
            return None
        try:
            r = await self._http.get(
                f"{self._url}/etapi/notes/{note_id}",
                headers={"Authorization": token},
                timeout=5.0,
            )
            if r.status_code != 200:
                return None
            return r.json()
        except Exception as exc:
            logger.debug(f"[mydeen/trilium] get_meta error: {exc}")
            return None


# ---------------------------------------------------------------------------
# Metadata extraction via LLM (reuses AstrBot's configured provider).
# ---------------------------------------------------------------------------

async def _extract_meta_via_llm(context: Context, user_msg: str, bot_msg: str) -> dict[str, Any]:
    """Ask the configured LLM for {title, category, tags, summary}.

    Uses whichever provider AstrBot is currently using. Fails soft — if the
    LLM refuses or returns junk, we fall back to sensible defaults.
    """
    prompt = (
        f"User: {user_msg[:300]}\nBot: {bot_msg[:300]}\n\n"
        'Return ONLY valid JSON, no markdown: '
        '{"title":"<max 60 chars>","category":"<Health|Finance|Tech & Tasks|Research|Calendar|People|General>",'
        '"tags":["<2-4 tags>"],"summary":"<max 100 chars>"}'
    )
    default = {
        "title": user_msg[:60] or "Conversation",
        "category": "General",
        "tags": [],
        "summary": "",
    }
    try:
        provider = context.get_using_provider()
        if provider is None:
            return default
        resp = await provider.text_chat(
            prompt=prompt,
            system_prompt="You are a note extractor. Reply ONLY with valid JSON, no markdown.",
        )
        raw = (getattr(resp, "completion_text", None) or "").strip()
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
        try:
            meta = json.loads(raw)
        except Exception:
            m = re.search(r"\{.*\}", raw, re.DOTALL)
            meta = json.loads(m.group()) if m else default
        return {**default, **meta}
    except Exception as exc:
        logger.debug(f"[mydeen/trilium] meta extraction failed: {exc}")
        return default


async def capture_to_trilium(
    trilium: TriliumClient,
    context: Context,
    user_msg: str,
    bot_msg: str,
    member_name: str,
) -> None:
    """Create a Trilium note summarising this exchange. Fire-and-forget."""
    if not trilium.enabled:
        return
    try:
        meta = await _extract_meta_via_llm(context, user_msg, bot_msg)
        title = str(meta.get("title") or user_msg[:60]).strip() or "Conversation"
        category = meta.get("category", "General")
        if category not in TRILIUM_CATEGORIES:
            category = "General"
        tags_raw = meta.get("tags", []) or []
        tags = [str(t) for t in tags_raw[:4]]
        tags = list({member_name.lower()} | set(tags))[:5]
        summary = str(meta.get("summary", "")).strip()

        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        tag_str = " ".join(f"#{t}" for t in tags)
        content = (
            f"<h2>{title}</h2>"
            f"<p><em>{ts} · {category} · {tag_str}</em></p>"
            f"<p>{summary}</p><hr/>"
            f"<p><strong>You:</strong> {user_msg[:600]}</p>"
            f"<p><strong>Zara:</strong> {bot_msg[:600]}</p>"
        )
        parent = TRILIUM_CATEGORIES[category]
        note_id = await trilium.create_note(parent, title[:60], content, tags)
        if note_id:
            logger.info(f"[mydeen/trilium] captured '{title}' → {category} ({note_id})")
    except Exception as exc:
        logger.debug(f"[mydeen/trilium] capture_to_trilium: {exc}")


# ---------------------------------------------------------------------------
# Trilium → Memory MCP background sync.
# ---------------------------------------------------------------------------

class MemoryMCPClient:
    """Minimal streamable-http client for memory-mcp, used by the sync loop.

    We talk to memory-mcp directly over HTTP rather than going through
    AstrBot's agent loop, because the sync is a headless background task
    with no event/context wrapper to feed into MCPTool.call().
    """

    def __init__(self) -> None:
        self._url = os.environ.get("MEMORY_MCP_URL", "https://memory.asikmydeen.com/mcp")
        self._token = os.environ.get("MEMORY_MCP_TOKEN", "")
        self._session_id: str = ""
        self._http = httpx.AsyncClient(timeout=20.0)

    async def close(self) -> None:
        await self._http.aclose()

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    async def call(self, tool_name: str, args: dict) -> str:
        if not self._token:
            return ""
        for attempt in range(2):
            try:
                if not self._session_id:
                    init = await self._http.post(
                        f"{self._url}?token={self._token}",
                        headers={
                            "Content-Type": "application/json",
                            "Accept": "application/json, text/event-stream",
                        },
                        json={
                            "jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {
                                "protocolVersion": "2024-11-05",
                                "capabilities": {},
                                "clientInfo": {"name": "astrbot-mydeen", "version": "1.0"},
                            },
                        },
                    )
                    self._session_id = init.headers.get("mcp-session-id", "")

                headers = {
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                }
                if self._session_id:
                    headers["Mcp-Session-Id"] = self._session_id

                r = await self._http.post(
                    f"{self._url}?token={self._token}",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": tool_name, "arguments": args},
                    },
                )
                if r.status_code in (400, 404, 410) and attempt == 0:
                    self._session_id = ""
                    continue
                for line in r.text.split("\n"):
                    if line.startswith("data:"):
                        data = json.loads(line[5:].strip())
                        content = data.get("result", {}).get("content") or [{}]
                        if content:
                            return content[0].get("text", "")[:3500]
                return ""
            except Exception as exc:
                logger.debug(f"[mydeen/trilium] memory-mcp call failed: {exc}")
                if attempt == 0:
                    self._session_id = ""
                    continue
                return ""
        return ""


async def sync_trilium_to_memory(
    trilium: TriliumClient,
    memory: "MemoryMCPClient",
) -> None:
    """Every 5 min, push manually-written Trilium notes into memory-mcp.

    Notes tagged `#source=bot` are skipped (those are captures we made).
    Everything else gets pushed to the memory_save MCP tool, then tagged
    `#source=bot` so we don't double-sync.
    """
    if not trilium.enabled:
        logger.info("[mydeen/trilium] TRILIUM_PASSWORD not set — sync disabled")
        return
    if not memory.enabled:
        logger.info("[mydeen/trilium] MEMORY_MCP_TOKEN not set — sync disabled")
        return

    await asyncio.sleep(60)  # let everything finish booting first

    while True:
        try:
            token = await trilium.auth()
            if not token:
                await asyncio.sleep(300)
                continue

            q = 'note.type = text AND NOT #source=bot'
            candidates = await trilium.search(q, limit=100)
            synced = 0

            for note in candidates:
                nid = note.get("noteId", "")
                title = note.get("title", "")
                meta = await trilium.get_meta(nid)
                if not meta:
                    continue

                mod = meta.get("dateModified") or meta.get("utcDateModified") or ""
                if trilium._last_sync_iso and mod and mod < trilium._last_sync_iso:
                    continue

                content = await trilium.get_content(nid)
                if not content or content == title:
                    continue
                content = content[:2000]

                result = await memory.call("memory_save", {
                    "content": f"{title}\n\n{content}",
                    "title": title,
                    "tags": ["from-trilium", "manual-note"],
                    "category": "general",
                })
                if not result:
                    logger.debug(f"[mydeen/trilium] memory_save empty for {nid}")
                    continue

                await trilium._add_label(nid, "source", "bot", token)
                synced += 1
                logger.info(f"[mydeen/trilium] synced '{title}' → memory-mcp")

            trilium._last_sync_iso = datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.000Z"
            )
            if synced:
                logger.info(f"[mydeen/trilium] {synced} notes → memory-mcp this cycle")

        except Exception as exc:
            logger.debug(f"[mydeen/trilium] sync_trilium_to_memory: {exc}")

        await asyncio.sleep(300)


# ---------------------------------------------------------------------------
# Plugin mixin — wires capture hook, search tool, and the sync loop.
# ---------------------------------------------------------------------------

class TriliumMixin(Star):
    """Host plugin must provide:
      * self._trilium: TriliumClient (created in __init__)
      * self._memory_mcp: MemoryMCPClient (created in __init__)
      * self._trilium_sync_task: asyncio.Task (spawned in initialize())
      * self._last_user_message dict mapping umo -> last user message text
      * self.store: FamilyStore (from the family_context module)
      * self._sender_id(event) -> str (from the family_context module)
    """

    _trilium: TriliumClient
    _memory_mcp: MemoryMCPClient
    _last_user_message: dict[str, str]

    @astr_filter.on_llm_request()
    async def _trilium_stash_user_message(self, event: "AstrMessageEvent", req):
        """Remember the latest user prompt so on_llm_response has something
        to capture alongside the response."""
        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo:
            return
        self._last_user_message[umo] = (event.message_str or "").strip()

    @astr_filter.on_llm_response()
    async def _trilium_capture_after_response(
        self, event: "AstrMessageEvent", response: "LLMResponse"
    ):
        if not self._trilium.enabled:
            return
        if getattr(response, "role", None) != "assistant":
            return  # skip tool / err roles
        chain = getattr(response, "result_chain", None)
        if chain is None:
            return
        try:
            bot_text = chain.get_plain_text()
        except Exception:
            return
        if not bot_text.strip():
            return

        umo = getattr(event, "unified_msg_origin", "") or ""
        user_msg = self._last_user_message.get(umo, "") or (event.message_str or "").strip()
        if not user_msg:
            return

        member = self.store.get(self._sender_id(event))  # provided by host plugin
        name = (member or {}).get("name", "User")

        # Fire and forget; do not block the message delivery.
        asyncio.create_task(
            capture_to_trilium(self._trilium, self.context, user_msg, bot_text, name)
        )

    # trilium_search is also exposed as an LLM tool, so the agent can mix
    # it into its tool-calling without needing an explicit MCP wiring.
    @astr_filter.llm_tool(name="trilium_search")
    async def trilium_search(self, event: "AstrMessageEvent", query: str) -> str:
        """Search the Mydeen family knowledge base (Trilium Notes).

        Args:
            query(string): search terms — matches titles and note content
        """
        if not self._trilium.enabled:
            return "Trilium search is disabled (TRILIUM_PASSWORD not set)."
        try:
            results = await self._trilium.search(query, limit=20)
        except Exception as exc:
            return f"Trilium search error: {exc}"
        if not results:
            return f"No notes found for '{query}'."
        top = results[:8]
        parts = []
        for n in top:
            nid = n.get("noteId", "")
            title = n.get("title", "") or "(untitled)"
            text = (await self._trilium.get_content(nid))[:400]
            parts.append(f"**{title}**\n{text}")
        return f"Found {len(results)} notes (showing {len(top)}):\n\n" + "\n\n---\n\n".join(parts)
