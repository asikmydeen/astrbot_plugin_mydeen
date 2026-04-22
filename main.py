"""astrbot_plugin_mydeen — Mydeen family context plugin for AstrBot.

Ports the multi-member Zara experience from the standalone aiogram bot
(`~/projects/telegram-bot/main.py`) into an AstrBot plugin. The MCP tool
surface itself is wired via AstrBot's native MCP integration (Tools → MCP
Servers in the WebUI); this plugin handles everything MCP cannot:

  * identifying which family member is speaking (platform sender → member)
  * injecting a per-role system prompt (Zara persona)
  * role-based tool access (child / parent / owner)
  * auto-filling the `member` param on family tools so logs attribute right
  * approval-based registration of new senders (owner gets inline buttons)

Module 1 of 4. Jobs polling, Trilium sync, and webhook notifications live in
sibling modules (jobs.py, trilium_sync.py, webhook.py) and are wired in
later revisions. This module is functional standalone.
"""

from __future__ import annotations

import os
from pathlib import Path

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.agent.tool import FunctionTool

import asyncio

from .family_store import VALID_ROLES, FamilyStore
from .jobs import JobPoller, JobsMixin
from .persona import build_persona_prompt
from .tool_policy import filter_tools_for_role, inject_member_param
from .trilium_sync import (
    MemoryMCPClient,
    TriliumClient,
    TriliumMixin,
    sync_trilium_to_memory,
)

PLUGIN_DATA_DIR = Path(os.environ.get("ASTRBOT_DATA_DIR", "/AstrBot/data")) / "plugin_data" / "mydeen"


@register(
    "astrbot_plugin_mydeen",
    "Asik Mydeen",
    "Mydeen family context — Zara persona, per-member prompts, role-based tools, approval registration, async job polling, Trilium sync.",
    "v0.3.0",
)
class MydeenPlugin(JobsMixin, TriliumMixin, Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self.store = FamilyStore(PLUGIN_DATA_DIR)
        # Pending unknown senders awaiting owner approval:
        #   { pending_user_id: {"name": str, "first_message": str} }
        # We keep the first message so we can reply to it after approval.
        self._pending: dict[str, dict] = {}
        self._jobs = JobPoller(context)
        self._trilium = TriliumClient()
        self._memory_mcp = MemoryMCPClient()
        self._last_user_message: dict[str, str] = {}
        self._trilium_sync_task: asyncio.Task | None = None
        logger.info(
            f"[mydeen] loaded with {len(self.store.all())} members; "
            f"owner_id={self.store.owner_id()}; "
            f"trilium={'on' if self._trilium.enabled else 'off'}; "
            f"memory_mcp={'on' if self._memory_mcp.enabled else 'off'}"
        )

    async def initialize(self):
        # Start the Trilium → memory-mcp sync loop
        if self._trilium.enabled and self._memory_mcp.enabled:
            self._trilium_sync_task = asyncio.create_task(
                sync_trilium_to_memory(self._trilium, self._memory_mcp)
            )
            logger.info("[mydeen] Trilium → memory-mcp sync loop started")

    async def terminate(self):
        if self._trilium_sync_task is not None:
            self._trilium_sync_task.cancel()
            try:
                await self._trilium_sync_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self._jobs.close()
        except Exception as exc:
            logger.debug(f"[mydeen] jobs.close failed: {exc}")
        try:
            await self._trilium.close()
        except Exception as exc:
            logger.debug(f"[mydeen] trilium.close failed: {exc}")
        try:
            await self._memory_mcp.close()
        except Exception as exc:
            logger.debug(f"[mydeen] memory_mcp.close failed: {exc}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _sender_id(self, event: AstrMessageEvent) -> str:
        """Best-effort platform-agnostic sender ID."""
        try:
            return str(event.get_sender_id())
        except Exception:
            pass
        return str(getattr(event, "sender_id", "") or getattr(event, "user_id", "") or "unknown")

    def _is_owner(self, event: AstrMessageEvent) -> bool:
        member = self.store.get(self._sender_id(event))
        return bool(member and member.get("role") == "owner")

    # ------------------------------------------------------------------
    # LLM hook — this is where the Zara persona actually gets injected.
    # Runs every time the bot is about to ask the LLM to respond to a user.
    # ------------------------------------------------------------------

    @filter.on_llm_request()
    async def inject_persona_and_filter_tools(
        self, event: AstrMessageEvent, req: ProviderRequest
    ):
        sender_id = self._sender_id(event)
        member = self.store.get(sender_id)
        if not member:
            # Unknown sender: leave system_prompt alone; registration flow
            # (below) will have already handled this message and short-circuited
            # the LLM call via event.stop_event(). If we're still here, the
            # registration flow decided not to block (owner-only tool use, etc).
            return

        persona = build_persona_prompt(member)
        if req.system_prompt:
            req.system_prompt = persona + "\n\n" + req.system_prompt
        else:
            req.system_prompt = persona

        # Role-based tool filter. Drop tools the role shouldn't see so the
        # LLM can't even attempt to call them.
        role = member.get("role", "parent")
        if role != "owner" and req.func_tool is not None:
            dropped = filter_tools_for_role(req.func_tool, role)
            for name in dropped:
                try:
                    req.func_tool.remove_tool(name)
                except Exception:
                    # Some ToolSet impls use different method names; fall back
                    # to filtering the internal list if present.
                    try:
                        req.func_tool.tools = [
                            t for t in req.func_tool.tools if getattr(t, "name", None) != name
                        ]
                    except Exception as exc:
                        logger.debug(f"[mydeen] could not drop tool {name}: {exc}")

    # ------------------------------------------------------------------
    # Auto-inject `member` param on family-scoped tool calls.
    # Runs right before each tool is actually invoked.
    # ------------------------------------------------------------------

    @filter.on_using_llm_tool()
    async def autofill_member(
        self, event: AstrMessageEvent, tool: FunctionTool, tool_args: dict | None
    ):
        if tool_args is None:
            return
        member = self.store.get(self._sender_id(event))
        if not member:
            return
        try:
            tool_name = getattr(tool, "name", "") or ""
            inject_member_param(tool_name, tool_args, member.get("name", ""))
        except Exception as exc:
            logger.debug(f"[mydeen] autofill_member failed: {exc}")

    # ------------------------------------------------------------------
    # Registration — unknown senders ask for approval from the owner.
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def gate_unknown_senders(self, event: AstrMessageEvent):
        sender_id = self._sender_id(event)
        if self.store.get(sender_id):
            return  # Known — let the normal pipeline continue.

        text = (event.message_str or "").strip()
        # Don't gate slash commands — owner needs /addmember to work before
        # there IS a registered owner on first boot.
        if text.startswith("/"):
            return

        owner_id = self.store.owner_id()
        if not owner_id:
            # No owner registered yet → bootstrap mode. Let AstrBot answer
            # but log a warning so the admin knows to run /addmember.
            logger.warning(
                f"[mydeen] unknown sender {sender_id} but no owner registered; "
                "run /addmember <your_id> <your_name> owner to bootstrap."
            )
            return

        # Stash first message and alert the owner.
        display = getattr(event, "get_sender_name", lambda: "")() or "unknown"
        self._pending[sender_id] = {"name": display, "first_message": text}
        await self._notify_owner_of_pending(event, sender_id, display, text)
        # Hold the user's message: don't let the LLM run until approved.
        event.stop_event()
        yield event.plain_result(
            "Hi — I'm Zara, the Mydeen family assistant. I've flagged your message to Asik for approval. "
            "Hang tight; once he taps the button you'll start getting replies."
        )

    async def _notify_owner_of_pending(
        self, event: AstrMessageEvent, sender_id: str, display_name: str, text: str
    ):
        owner_id = self.store.owner_id()
        if not owner_id:
            return
        msg = (
            f"New sender requesting access.\n"
            f"Platform id: {sender_id}\n"
            f"Display name: {display_name}\n"
            f"First message: {text[:200]}\n\n"
            f"To approve, reply with:\n"
            f"  /addmember {sender_id} <Name> <role>\n"
            f"role ∈ owner | parent | child\n\n"
            f"To block, ignore. The sender won't get replies until approved."
        )
        try:
            await self.context.send_message(
                self._owner_umo(event, owner_id),
                MessageChain().message(msg),
            )
        except Exception as exc:
            # Fall back: just log. The owner can still manually /addmember.
            logger.error(f"[mydeen] could not DM owner {owner_id}: {exc}")

    def _owner_umo(self, event: AstrMessageEvent, owner_id: str) -> str:
        """Build a unified message origin string for the owner on the same platform.

        AstrBot's UMO format is `<platform>:<type>:<session>` (see AstrBot docs).
        For Telegram, a direct message to a user uses the user's numeric id as
        session. We reuse the current event's platform so owner notifications
        go through the same adapter they registered on.
        """
        try:
            umo = event.unified_msg_origin or ""
            parts = umo.split(":")
            if len(parts) >= 2:
                return f"{parts[0]}:FriendMessage:{owner_id}"
        except Exception:
            pass
        # Best-effort fallback — Telegram default.
        return f"aiocqhttp:FriendMessage:{owner_id}"

    # ------------------------------------------------------------------
    # Owner-only admin commands
    # ------------------------------------------------------------------

    @filter.command("members")
    async def cmd_members(self, event: AstrMessageEvent):
        """List all registered family members (owner only)."""
        if not self._is_owner(event):
            yield event.plain_result("That command is for Asik.")
            return
        members = self.store.all()
        if not members:
            yield event.plain_result("No members registered yet.")
            return
        lines = ["Registered members:"]
        for uid, m in members.items():
            bio = f" — {m['bio']}" if m.get("bio") else ""
            lines.append(f"  • {m.get('name','?')} ({m.get('role','?')}) [id={uid}]{bio}")
        yield event.plain_result("\n".join(lines))

    @filter.command("addmember")
    async def cmd_addmember(self, event: AstrMessageEvent):
        """Register a family member. Usage: /addmember <user_id> <name> <role>.

        Bootstrap shortcut: on a fresh install with no owner yet, you can just
        run `/addmember` from your own chat and it'll claim the owner seat as
        "Asik" automatically. From then on, you (the owner) add others with the
        full three-argument form.
        """
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=3)
        owner_id = self.store.owner_id()

        # Bootstrap mode: no owner yet. Any shape of /addmember claims owner.
        if owner_id is None:
            sender_id = self._sender_id(event)
            if len(parts) >= 4:
                target_id, name, role = parts[1], parts[2], parts[3].lower()
            elif len(parts) == 3:
                # /addmember <id> <name>  →  auto-role owner
                target_id, name, role = parts[1], parts[2], "owner"
            elif len(parts) == 2:
                # /addmember <id>  →  auto-name Asik, auto-role owner
                target_id, name, role = parts[1], "Asik", "owner"
            else:
                # bare /addmember  →  caller becomes owner Asik
                target_id, name, role = sender_id, "Asik", "owner"
            if role not in VALID_ROLES:
                yield event.plain_result(
                    f"Invalid role {role!r}. Must be one of: {', '.join(sorted(VALID_ROLES))}"
                )
                return
            self.store.upsert(target_id, name, role)
            yield event.plain_result(
                f"Bootstrapped: {name} ({role}) registered with id {target_id}.\n"
                "From now on /addmember requires the full form: "
                "/addmember <user_id> <name> <role>"
            )
            return

        # Post-bootstrap: full form required, owner-only.
        if not self._is_owner(event):
            yield event.plain_result("That command is for Asik.")
            return
        if len(parts) < 4:
            yield event.plain_result(
                "Usage: /addmember <user_id> <name> <role>\n"
                "role must be one of: owner, parent, child"
            )
            return
        target_id, name, role = parts[1], parts[2], parts[3].lower()
        if role not in VALID_ROLES:
            yield event.plain_result(f"role must be one of: {', '.join(sorted(VALID_ROLES))}")
            return

        try:
            self.store.upsert(target_id, name, role)
        except Exception as exc:
            yield event.plain_result(f"Failed: {exc}")
            return

        held = self._pending.pop(target_id, None)
        msg = f"Registered {name} ({role}) with id {target_id}."
        if held:
            msg += f"\nThey had a pending message: {held['first_message'][:120]!r}. They can resend it now."
        yield event.plain_result(msg)

    @filter.command("setbio")
    async def cmd_setbio(self, event: AstrMessageEvent):
        """Set a member's bio. Usage: /setbio <name> <bio...>."""
        if not self._is_owner(event):
            yield event.plain_result("That command is for Asik.")
            return
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            yield event.plain_result("Usage: /setbio <name> <bio text>")
            return
        _, name, bio = parts
        if self.store.set_bio(name, bio):
            yield event.plain_result(f"Updated bio for {name}.")
        else:
            yield event.plain_result(f"No member named {name!r}. Try /members.")

    @filter.command("removemember")
    async def cmd_removemember(self, event: AstrMessageEvent):
        """Remove a member. Usage: /removemember <user_id>."""
        if not self._is_owner(event):
            yield event.plain_result("That command is for Asik.")
            return
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            yield event.plain_result("Usage: /removemember <user_id>")
            return
        target_id = parts[1]
        if self.store.remove(target_id):
            yield event.plain_result(f"Removed {target_id}.")
        else:
            yield event.plain_result(f"No member with id {target_id}.")

    @filter.command("whoami")
    async def cmd_whoami(self, event: AstrMessageEvent):
        """Show who AstrBot thinks you are. Handy for debugging."""
        sender_id = self._sender_id(event)
        m = self.store.get(sender_id)
        if not m:
            hint = "Ask Asik to run: /addmember " + sender_id + " <your_name> <role>"
            if self.store.owner_id() is None:
                hint = "No owner registered yet. Run: /addmember (no args — you'll be owner Asik)."
            yield event.plain_result(
                f"Not registered. Your platform id is: {sender_id}\n{hint}"
            )
            return
        bio = f"\nBio: {m['bio']}" if m.get("bio") else ""
        yield event.plain_result(
            f"You are {m['name']} ({m['role']}).\nPlatform id: {sender_id}{bio}"
        )
