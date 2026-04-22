# astrbot_plugin_mydeen

Mydeen family context plugin for [AstrBot](https://github.com/AstrBotDevs/AstrBot). Ports the multi-member Zara experience from a standalone aiogram Telegram bot into an AstrBot plugin.

## What this does

AstrBot's built-in MCP integration handles all the tool calls (memory, life, ship, agent MCP servers). This plugin handles everything MCP cannot:

- **Identify who's speaking** — maps platform sender id → family member
- **Zara persona** — per-role system prompt injection (owner / parent / child)
- **Role-based tool access** — children can't call `ship_*`, parents can't call infra/crew tools
- **Auto-fill `member`** — logs attribute to the speaker automatically
- **Approval registration** — unknown senders are gated until the owner runs `/addmember`

## Install (AstrBot WebUI)

1. WebUI → Plugins → Install from URL
2. Paste: `https://github.com/AsikMydeen/astrbot_plugin_mydeen`
3. Click Install
4. Set env var on the AstrBot container: `MYDEEN_OWNER_ID=<your telegram user id>`
5. Restart the plugin or AstrBot

## Env vars

| Var | Required | Purpose |
|---|---|---|
| `MYDEEN_OWNER_ID` | yes (first boot) | Auto-registers the owner (Asik) on first load. Set to your Telegram user id. |
| `MYDEEN_FAMILY_CONFIG` | no | JSON string to seed members: `{"123":{"name":"Nikkath","role":"parent","bio":"..."}}` |

## Commands

| Command | Who | Purpose |
|---|---|---|
| `/whoami` | anyone | Show your platform id + registration status |
| `/members` | owner | List all registered members |
| `/addmember <id> <name> <role>` | owner | Register a member (role: owner, parent, child) |
| `/setbio <name> <bio>` | owner | Attach context bio to a member's persona |
| `/removemember <id>` | owner | Remove a member |

## Roles

- **owner** — full access to all MCP tools across memory/life/ship/agent
- **parent** — memory, calendar, health, expense, mood, meal, chore, food, digest, family context, shortcuts
- **child** — read-only family calendar, memory search, trilium search, chore list, countdown list, today's health summary

## How it works

- `@filter.on_llm_request` hook injects the Zara system prompt before every LLM call. Uses role → template from `persona.py`.
- Same hook filters `ProviderRequest.func_tool` down to what the speaker's role is allowed to call. See `tool_policy.py`.
- `@filter.on_using_llm_tool` hook auto-fills the `member` parameter when a family tool (cal_add, chore_add, mood_checkin, etc.) is called without one.
- `@filter.event_message_type(ALL)` hook gates unknown senders. Their first message is held; the owner gets a DM with instructions to approve via `/addmember`.

## Storage

Family members live in `/AstrBot/data/plugin_data/mydeen/family_members.json` (inside the container). AstrBot's `astrbot_data` volume keeps this across redeploys.

## Status

- [x] Module 1 — family context + Zara persona + role-based tool filtering (this repo)
- [ ] Module 2 — async job polling for predict/research/crew
- [ ] Module 3 — Trilium bi-directional sync
- [ ] Module 4 — external notification webhook (PR/Retry buttons)
