"""Async job polling — pushes results back when a long-running MCP tool finishes.

When agent-mcp tools (`research`, `predict`, `plan`, `crew_feature`,
`crew_bugfix`, `crew_audit`, `agent_run`, `tutor_solve`, `career_eval`,
`career_scan`) accept a job they return a `job_<hex>` token and continue in the
background on the agent-platform service. The AstrBot agent loop doesn't know
to poll — it just treats the job id as the final tool result.

This module hooks `@filter.on_llm_tool_respond`, scans the tool result for
`job_<hex>`, and spawns a 25-minute poller against the agent-platform. When the
job finishes we push a new message into the originating chat via
`context.send_message`.

Mirrors `poll_job_until_done()` at `telegram-bot/main.py:381-428`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import TYPE_CHECKING, Any

import httpx

from astrbot.api import logger
from astrbot.api.event import MessageChain
from astrbot.api.event import filter as astr_filter
from astrbot.api.star import Context, Star

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent
    from astrbot.core.agent.tool import FunctionTool
    from mcp.types import CallToolResult


JOB_ID_RE = re.compile(r"\bjob_([a-f0-9]{8,})\b", re.IGNORECASE)

# Tools known to return async job ids. If a tool not in this set happens to
# return a string matching job_<hex>, we still treat it as an async job —
# the set is just a positive hint for logging.
_ASYNC_TOOL_HINTS = {
    "research",
    "predict",
    "plan",
    "crew_feature",
    "crew_bugfix",
    "crew_audit",
    "agent_run",
    "tutor_solve",
    "career_eval",
    "career_scan",
}


class JobPoller:
    """Tracks pending jobs and polls agent-platform until they finish.

    One instance lives on the plugin and is shared across all chats.
    """

    POLL_INTERVAL = 15  # seconds
    MAX_POLLS = 100      # 100 × 15s = 25 min

    def __init__(self, context: Context):
        self.context = context
        self._pending: dict[str, dict[str, Any]] = {}
        self._platform_url = os.environ.get(
            "AGENT_PLATFORM_URL", "https://agent-platform.asikmydeen.com"
        ).rstrip("/")
        self._platform_token = os.environ.get("AGENT_PLATFORM_TOKEN", "")
        self._client = httpx.AsyncClient(timeout=30)
        if not self._platform_token:
            logger.warning(
                "[mydeen/jobs] AGENT_PLATFORM_TOKEN is not set — job polling will likely 401."
            )

    async def close(self) -> None:
        await self._client.aclose()

    def track(self, job_id: str, umo: str, tool_name: str) -> None:
        """Register a job and spawn the poller if not already running."""
        if job_id in self._pending:
            return
        self._pending[job_id] = {
            "umo": umo,
            "tool": tool_name,
            "started_at": time.time(),
        }
        logger.info(f"[mydeen/jobs] tracking {job_id} (tool={tool_name}) for {umo}")
        asyncio.create_task(self._poll(job_id))

    def list_pending(self) -> list[dict[str, Any]]:
        return [{"job_id": jid, **info} for jid, info in self._pending.items()]

    async def status(self, job_id: str) -> dict[str, Any] | None:
        """One-off status check (used by /job <id>)."""
        try:
            r = await self._client.get(
                f"{self._platform_url}/jobs/{job_id}",
                headers={"Authorization": f"Bearer {self._platform_token}"},
            )
            if r.status_code != 200:
                return None
            return r.json()
        except Exception as exc:
            logger.warning(f"[mydeen/jobs] status check for {job_id} failed: {exc}")
            return None

    async def _poll(self, job_id: str) -> None:
        info = self._pending.get(job_id)
        if not info:
            return
        umo = info["umo"]
        tool_name = info["tool"]

        for attempt in range(self.MAX_POLLS):
            await asyncio.sleep(self.POLL_INTERVAL)

            # The user may have cancelled / the job may have been dequeued.
            if job_id not in self._pending:
                return

            try:
                r = await self._client.get(
                    f"{self._platform_url}/jobs/{job_id}",
                    headers={"Authorization": f"Bearer {self._platform_token}"},
                )
                if r.status_code == 401:
                    logger.error("[mydeen/jobs] 401 from agent-platform — check AGENT_PLATFORM_TOKEN")
                    await self._notify(umo, f"Job {job_id}: auth failed (AGENT_PLATFORM_TOKEN invalid).")
                    self._pending.pop(job_id, None)
                    return
                if r.status_code != 200:
                    continue

                job = r.json()
                status = job.get("status", "unknown")

                if status == "done":
                    text = _format_output(tool_name, job.get("output"))
                    await self._notify(umo, text)
                    self._pending.pop(job_id, None)
                    logger.info(f"[mydeen/jobs] {job_id} done after {attempt+1} polls")
                    return

                if status in ("failed", "cancelled"):
                    err = str(job.get("error", "Unknown error"))[:500]
                    await self._notify(umo, f"{tool_name} {status}: {err}")
                    self._pending.pop(job_id, None)
                    return

            except Exception as exc:
                logger.warning(f"[mydeen/jobs] poll error {job_id} attempt {attempt+1}: {exc}")

        # Timeout.
        await self._notify(
            umo,
            f"{tool_name} job {job_id} timed out after {self.MAX_POLLS * self.POLL_INTERVAL // 60} min. "
            f"Check manually: /job {job_id}",
        )
        self._pending.pop(job_id, None)

    async def _notify(self, umo: str, text: str) -> None:
        try:
            chain = MessageChain().message(text)
            await self.context.send_message(umo, chain)
        except Exception as exc:
            logger.error(f"[mydeen/jobs] failed to push result to {umo}: {exc}")


def _format_output(tool_name: str, output: Any) -> str:
    if output is None:
        return f"{tool_name} finished with no output."
    if isinstance(output, dict):
        # Match the key-extraction order of the original telegram-bot.
        for key in ("result", "summary", "answer", "report"):
            if output.get(key):
                return f"{tool_name} complete:\n\n{output[key]}"
        try:
            return f"{tool_name} complete:\n\n```json\n{json.dumps(output, indent=2)[:3500]}\n```"
        except Exception:
            return f"{tool_name} complete."
    return f"{tool_name} complete:\n\n{str(output)[:3800]}"


def extract_tool_result_text(result: "CallToolResult | None") -> str:
    """Pull text out of a CallToolResult.content list of TextContent blocks."""
    if result is None:
        return ""
    try:
        parts: list[str] = []
        for block in getattr(result, "content", None) or []:
            text = getattr(block, "text", None)
            if text:
                parts.append(str(text))
        return "\n".join(parts)
    except Exception:
        return ""


def find_job_id(text: str) -> str | None:
    m = JOB_ID_RE.search(text)
    return m.group(0) if m else None


# ---------------------------------------------------------------------------
# Mixin for the main plugin class
# ---------------------------------------------------------------------------

class JobsMixin(Star):
    """Attach to a Star plugin to get job tracking + /job command.

    The host plugin must:
      * initialize `self._jobs = JobPoller(context)` in __init__
      * await `self._jobs.close()` in terminate()
    """

    _jobs: JobPoller

    @astr_filter.on_llm_tool_respond()
    async def _jobs_on_tool_respond(
        self,
        event: "AstrMessageEvent",
        tool: "FunctionTool",
        tool_args: dict | None,
        tool_result: "CallToolResult | None",
    ):
        if tool_result is None:
            return
        tool_name = getattr(tool, "name", "") or ""
        text = extract_tool_result_text(tool_result)
        job_id = find_job_id(text)
        if not job_id:
            return
        if tool_name and tool_name not in _ASYNC_TOOL_HINTS:
            # Could be a false positive — log but still track (cheap).
            logger.info(f"[mydeen/jobs] saw job_id in unexpected tool {tool_name}")
        umo = getattr(event, "unified_msg_origin", "") or ""
        if not umo:
            logger.warning(f"[mydeen/jobs] no UMO on event for job {job_id}; cannot push result later")
            return
        self._jobs.track(job_id, umo, tool_name or "agent")

    @astr_filter.command("job")
    async def _jobs_cmd_job(self, event: "AstrMessageEvent"):
        """List pending jobs, or check status of a specific job.

        Usage: /job            — list all pending
               /job <job_id>   — show status of a specific job
        """
        text = (event.message_str or "").strip()
        parts = text.split(maxsplit=1)

        if len(parts) < 2:
            pending = self._jobs.list_pending()
            if not pending:
                yield event.plain_result("No pending jobs.")
                return
            lines = [f"Pending jobs ({len(pending)}):"]
            now = time.time()
            for p in pending:
                elapsed = int(now - p["started_at"])
                lines.append(f"  • {p['job_id']} ({p['tool']}) — {elapsed}s elapsed")
            yield event.plain_result("\n".join(lines))
            return

        job_id = parts[1].strip()
        status = await self._jobs.status(job_id)
        if status is None:
            yield event.plain_result(f"Could not fetch status for {job_id}.")
            return
        st = status.get("status", "unknown")
        summary = f"Job {job_id}: {st}"
        if st == "done":
            summary += "\n\n" + _format_output(status.get("tool", "job"), status.get("output"))
        elif st in ("failed", "cancelled"):
            summary += f"\nerror: {str(status.get('error', ''))[:400]}"
        yield event.plain_result(summary)
