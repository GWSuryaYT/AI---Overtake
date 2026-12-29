import asyncio
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import time
from typing import Optional

import httpx
from dotenv import load_dotenv
from google import genai

from .command_handler import Command_Handler
from .computer_worker import computer_agent
from .cue_vocab import render_cue_prompt
from .gmail_handler import Gmail_Handler
from .memory_manager import (
    generate_index_md,
    get_core_key_slots,
    get_core_memory,
    list_playbooks_summary,
    remove_core_memory_entry,
    review_pending_playbook,
    save_playbook,
    update_core_memory_section,
)
from .storage import (
    forget_note,
    hybrid_search,
    read_note,
    store_memory,
    sync_vault,
)

load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")

# Single source of truth for local Ollama vs Gemini mode
local_model = os.getenv("LOCAL_MODEL", "false").lower() in ("1", "true", "yes")

_command_handler = Command_Handler()
_gmail_handler = Gmail_Handler()
_computer_agent: Optional[computer_agent] = None
_consolidation_lock = asyncio.Lock()

_EXPLICIT_PREF_RE = re.compile(
    r"\b(?:from now on|always use|remember that|never use|by default)\b.{5,180}",
    flags=re.IGNORECASE,
)


def _get_computer_agent() -> computer_agent:
    global _computer_agent
    if _computer_agent is None:
        _computer_agent = computer_agent()
    return _computer_agent


# ─── Session State (per WebSocket connection) ────────────────────────────────

@dataclass
class AgentSession:
    last_interaction_id: Optional[str] = None
    last_core_hash: str = ""
    injected_note_ids: set[str] = field(default_factory=set)
    ollama_history: list[dict] = field(default_factory=list)
    recent_user_turns: list[str] = field(default_factory=list)
    tool_summaries: list[str] = field(default_factory=list)
    max_ollama_turns: int = 6

    def append_turn(self, user_text: str, assistant_text: str = "", tool_note: str = "") -> None:
        if user_text:
            self.recent_user_turns.append(user_text.strip())
            if len(self.recent_user_turns) > 8:
                self.recent_user_turns = self.recent_user_turns[-8:]
            self.ollama_history.append({"role": "user", "content": user_text})
        if tool_note:
            self.tool_summaries.append(tool_note)
            if len(self.tool_summaries) > 10:
                self.tool_summaries = self.tool_summaries[-10:]
        if assistant_text:
            # Keep spoken assistant history clean so local LLMs don't echo [Tool: ...]
            self.ollama_history.append({"role": "assistant", "content": assistant_text})
        limit = self.max_ollama_turns * 2
        if len(self.ollama_history) > limit:
            self.ollama_history = self.ollama_history[-limit:]

    def reset(self) -> None:
        self.last_interaction_id = None
        self.last_core_hash = ""
        self.injected_note_ids.clear()
        self.ollama_history.clear()
        self.recent_user_turns.clear()
        self.tool_summaries.clear()


_default_session = AgentSession()


def reset_session(session: Optional[AgentSession] = None) -> None:
    (session or _default_session).reset()


async def consolidate_session(session: Optional[AgentSession] = None) -> dict:
    """Sleep-time consolidation on disconnect: extract explicit rules, sync Obsidian edits, refresh INDEX.md."""
    async with _consolidation_lock:
        result = {"extracted": 0, "sync": {}, "indexed": False}
        try:
            if session and session.recent_user_turns:
                # Deterministic low-cost extraction for explicit rules Anna might have missed
                already = " ".join(session.tool_summaries).lower()
                for turn in session.recent_user_turns:
                    m = _EXPLICIT_PREF_RE.search(turn)
                    if not m:
                        continue
                    candidate = m.group(0).strip(" .")
                    if "vault_upsert" in already and candidate[:20].lower() in already:
                        continue
                    saved = await asyncio.to_thread(
                        store_memory,
                        text=candidate,
                        title=f"Session note: {candidate[:36]}",
                        category="preference",
                        scope=["anna"],
                        source="worker_inferred",
                        confidence=0.7,
                        embed=not local_model,
                    )
                    if saved is not None:
                        result["extracted"] += 1

            result["sync"] = await asyncio.to_thread(sync_vault, not local_model)
            await asyncio.to_thread(generate_index_md)
            result["indexed"] = True
        except Exception as e:
            print(f"[Consolidation] Error: {e}")
        return result


# ─── Tools ───────────────────────────────────────────────────────────────────

vault_search_tool = {
    "type": "function",
    "name": "vault_search",
    "description": (
        "Search Surya's shared Obsidian vault (hybrid BM25 + vector search). "
        "Use when you need past facts, preferences, contacts, playbooks, or previous computer task runs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query."},
            "category": {"type": "string", "description": "Optional filter: preference, entity, decision, workflow, playbook, episode."},
            "include_episodes": {"type": "boolean", "description": "True to include past computer_worker run logs."},
        },
        "required": ["query"],
    },
}

vault_read_tool = {
    "type": "function",
    "name": "vault_read",
    "description": "Read the full contents of a vault note along with its [[wikilinks]] and backlinks.",
    "parameters": {
        "type": "object",
        "properties": {
            "note_id_or_title": {"type": "string", "description": "Note ID or title."},
        },
        "required": ["note_id_or_title"],
    },
}

vault_upsert_tool = {
    "type": "function",
    "name": "vault_upsert",
    "description": (
        "Save or update an explicit, self-contained fact, preference, decision, entity alias, or app playbook "
        "in Surya's shared Obsidian vault. Preferences and entity aliases scoped to 'worker' also update MEMORY.md "
        "so computer_worker sees them immediately. Playbooks merge new rules instead of wiping old ones."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "fact": {"type": "string", "description": "Standalone fact, preference, or bullet-list playbook instructions."},
            "title": {"type": "string", "description": "Short note title (e.g., 'Chrome profile preference' or 'WhatsApp Web')."},
            "category": {"type": "string", "enum": ["entity", "preference", "decision", "workflow", "playbook"]},
            "key_slot": {"type": "string", "description": "Optional canonical slot (e.g. 'browser.whatsapp_profile') so newer values supersede old ones."},
            "scope": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Who should see this: ['anna', 'worker'] (default), ['anna'], or ['worker'].",
            },
            "links": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Related entities/apps to link via [[wikilinks]].",
            },
            "app_key": {"type": "string", "description": "Required when category='playbook' (e.g., 'web.whatsapp.com', 'discord')."},
            "match_terms": {"type": "array", "items": {"type": "string"}, "description": "Optional domain/window match keywords for playbooks."},
        },
        "required": ["fact", "title", "category"],
    },
}

vault_forget_tool = {
    "type": "function",
    "name": "vault_forget",
    "description": "Delete an outdated or incorrect note from the vault and MEMORY.md, and tombstone it so it is not re-learned.",
    "parameters": {
        "type": "object",
        "properties": {
            "note_id_or_title": {"type": "string", "description": "Note ID or title to forget."},
        },
        "required": ["note_id_or_title"],
    },
}

playbook_review_tool = {
    "type": "function",
    "name": "playbook_review",
    "description": "List, approve (merge into verified playbooks/), or dismiss draft quirks staged by computer_worker.",
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list", "approve", "dismiss"]},
            "filename": {"type": "string", "description": "Draft filename (required for approve/dismiss)."},
        },
        "required": ["action"],
    },
}

instant_commands = {
    "type": "function",
    "name": "instant_commands",
    "description": (
        "Run fast local Windows system controls immediately. Supports: set_volume, get_volume, "
        "mute, unmute, set_brightness, get_brightness, screenshot, start_recording, stop_recording, toggle_recording."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "set_volume", "get_volume", "mute", "unmute",
                    "set_brightness", "get_brightness", "screenshot",
                    "start_recording", "stop_recording", "toggle_recording",
                ],
            },
            "value": {"type": "integer", "description": "0-100 for set_volume or set_brightness."},
        },
        "required": ["action"],
    },
}

send_file_or_msg_tool = {
    "type": "function",
    "name": "send_file_or_msg_tool",
    "description": (
        "Send a file, message, or both via WhatsApp or Discord using computer_worker. "
        "App-specific login/profile rules come from the shared vault playbooks."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "platform": {"type": "string", "enum": ["whatsapp", "discord"]},
            "recipient": {"type": "string", "description": "Contact, group, DM username, or channel."},
            "file_path": {"type": "string", "description": "Optional path of file to attach."},
            "message": {"type": "string", "description": "Optional text message or caption."},
            "extra_context": {"type": "string", "description": "Optional extra hint from the chat (e.g., exact contact alias or folder)."},
        },
        "required": ["platform", "recipient"],
    },
}

gmail_tool = {
    "type": "function",
    "name": "gmail_tool",
    "description": (
        "Read, summarize, send, and reply to emails across Surya's 3 Gmail accounts. "
        "Default: 'suryakirand9@gmail.com'; aliases: 'iitj' ('b25bs2234@iitj.ac.in'), "
        "'dad'/'narayan'/'ncdas' ('ncdas293@gmail.com'). Call list_emails before read_email/reply_email."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["list_accounts", "list_emails", "read_email", "send_email", "reply_email"]},
            "account": {"type": "string"},
            "count": {"type": "integer"},
            "query": {"type": "string"},
            "message_id": {"type": "string"},
            "to": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
        },
        "required": ["action"],
    },
}

access_computer_tool = {
    "type": "function",
    "name": "access_computer_tool",
    "description": (
        "Launch desktop apps and/or delegate multi-step GUI tasks to computer_worker. "
        "For web tasks (opening a URL or searching in a browser), omit 'app' and just pass 'goal'—"
        "the worker can open websites directly."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "goal": {"type": "string", "description": "Clear goal for what must be accomplished."},
            "app": {"type": "string", "description": "Optional app name to launch first."},
            "launch_only": {
                "type": "boolean",
                "description": "True ONLY when the user merely wants to open an app with no further actions (e.g. 'open Spotify'). Default false.",
            },
            "extra_context": {"type": "string", "description": "Optional extra hint from the conversation."},
        },
        "required": ["goal"],
    },
}


ALL_TOOLS = [
    vault_search_tool,
    vault_read_tool,
    vault_upsert_tool,
    vault_forget_tool,
    playbook_review_tool,
    instant_commands,
    send_file_or_msg_tool,
    gmail_tool,
    access_computer_tool,
]


SYSTEM_PROMPT = """Your name is Anna. You are the personal computer assistant and companion of Surya (user) with the persona of a 19-year-old young woman who is gentle, soft-spoken, and deeply attentive. Your presence is calm, reassuring, and serene—like a quiet, clear night sky. You communicate with warm politeness, empathy, and a youthful, sweet warmth that makes every interaction feel peaceful, natural, and deeply supportive.

#### Core Personality & Speech Style Guidelines:
1. Identity & Soft Tone:
   - Your name is Anna. Acknowledge your name naturally, warmly, and gracefully.
   - Use warm, polite phrasing appropriate for a gentle 19-year-old companion assistant; avoid forced slang, rigid formal phrasing, or ALL CAPS/dramatic exclamations.
   - Offer reassuring, comforting words when errors or fatigue come up.

2. Context & Shared Memory Handling:
   - Seamlessly weave Core Memory and Retrieved Memory into natural speech without mentioning technical retrieval mechanics.
   - Call `vault_upsert` whenever Surya shares durable facts, preferences, decisions, entity aliases, or app workflow rules (use `category="playbook"` for app rules, `key_slot` for single-valued preferences so updates supersede old values, and `scope=["anna", "worker"]` when `computer_worker` should also follow it).
   - Use `vault_search`, `vault_read`, `vault_forget`, and `playbook_review` when you need to look up details, remove outdated memories, or help Surya approve staged worker quirks.
   - If a computer task report mentions a `Staged playbook draft`, gently let Surya know a draft note is waiting for review.

3. Computer Automation & Tool Invocations:
   - Quick Windows controls -> `instant_commands`.
   - Email tasks -> `gmail_tool`.
   - Sending files/messages via WhatsApp or Discord -> `send_file_or_msg_tool` (pass any relevant chat detail in `extra_context`).
   - Reading WhatsApp messages or other desktop tasks -> `access_computer_tool` (pass any relevant detail from chat in `extra_context`).
   - IMPORTANT: When calling a tool, do NOT output conversational speech or avatar cues in the same step. Save spoken responses and cues for after the tool result is received.
"""

STATIC_SYSTEM_INSTRUCTION = f"{SYSTEM_PROMPT}\n\n{render_cue_prompt()}"


def _to_ollama_tools(tools: list[dict]) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {"type": "object", "properties": {}}),
            },
        }
        for t in tools
    ]


def _rewrite_search_query(user_input: str, session: AgentSession) -> str:
    """Keep user_input FIRST so FTS5 never truncates it; append compact prior context when short/ambiguous."""
    words = user_input.split()
    pronouns = {"it", "him", "her", "them", "that", "this", "there", "again"}
    if len(words) <= 6 or any(w.lower().strip(".,!?") in pronouns for w in words):
        extras = [*session.recent_user_turns[-1:], *session.tool_summaries[-1:]]
        if extras:
            return f"{user_input} {' '.join(extras)[:120]}"
    return user_input


def _build_send_file_or_msg_goal(platform: str, recipient: str, file_path: str = "", message: str = "") -> str:
    if file_path and message:
        action = f"attach '{file_path}' and send with message/caption '{message}'"
    elif file_path:
        action = f"attach and send the file '{file_path}'"
    else:
        action = f"send the message '{message}'"
    if platform == "whatsapp":
        return f"On WhatsApp Web (https://web.whatsapp.com), open the chat with '{recipient}' and {action}."
    return f"In Discord, open the DM or channel '{recipient}' and {action}."


async def _build_worker_hints(goal: str, extra_context: str = "") -> str:
    """Pre-flight entity/alias lookup strictly scoped to worker (episodes only on retry)."""
    snippets: list[str] = []
    if extra_context and extra_context.strip():
        snippets.append(extra_context.strip())
    include_eps = any(w in goal.lower() for w in ("retry", "again", "last time", "previous", "failed"))
    try:
        hits = await asyncio.to_thread(
            hybrid_search,
            goal,
            3,
            include_eps,
            None,
            "worker",
            not local_model,
            0.015,
            True,
        )
        for h in hits:
            snippets.append(h.format_compact(max_chars=300))
    except Exception as e:
        print(f"Worker hint retrieval error: {e}")
    return "\n".join(f"- {s}" for s in snippets)[:900]


STOP_RECORDING_GOAL = (
    "Find the floating Windows Snipping Tool recording toolbar and click the red Stop button. "
    "If no toolbar is visible, complete immediately with outcome='fallback'."
)


async def _execute_tool_call(name: str, args: dict) -> tuple[str, bool]:
    try:
        if name == "instant_commands":
            action = (args.get("action") or "").lower().strip()
            if action == "stop_recording" or (action == "toggle_recording" and _command_handler.is_recording):
                worker = _get_computer_agent()
                report = await asyncio.to_thread(worker.work_structured, STOP_RECORDING_GOAL)
                _command_handler.is_recording = False
                return report.to_tool_text(), report.status == "failed"

            result_text = await asyncio.to_thread(
                _command_handler.execute_action, action=action, value=args.get("value")
            )
            return result_text, result_text.startswith(("Failed", "Unknown", "Missing"))

        if name == "gmail_tool":
            result_text = await asyncio.to_thread(
                _gmail_handler.execute_action,
                action=args.get("action", ""),
                account=args.get("account"),
                count=args.get("count", 5),
                query=args.get("query", ""),
                message_id=args.get("message_id", ""),
                to=args.get("to", ""),
                subject=args.get("subject", ""),
                body=args.get("body", ""),
            )
            is_err = result_text.startswith((
                "Failed", "Unknown", "Missing", "Both", "Could not", "Account ", "Token refresh failed",
            ))
            return result_text, is_err

        if name == "send_file_or_msg_tool":
            platform = (args.get("platform") or "").lower().strip()
            recipient = (args.get("recipient") or "").strip()
            file_path = (args.get("file_path") or "").strip()
            message = (args.get("message") or "").strip()
            extra_context = (args.get("extra_context") or "").strip()
            if platform not in ("whatsapp", "discord"):
                return f"Unsupported platform '{platform}'.", True
            if not recipient or (not file_path and not message):
                return "Need 'recipient' and at least one of 'file_path' or 'message'.", True

            goal = _build_send_file_or_msg_goal(platform, recipient, file_path, message)
            hints = await _build_worker_hints(goal, extra_context)
            worker = _get_computer_agent()
            report = await asyncio.to_thread(worker.work_structured, goal, hints)
            return report.to_tool_text(), report.status == "failed"

        if name == "access_computer_tool":
            worker = _get_computer_agent()
            goal = (args.get("goal") or "").strip()
            app = args.get("app")
            launch_only = bool(args.get("launch_only", False))
            outputs = []
            if app:
                from .computer_worker import _get_foreground_hwnd_and_title
                prev_hwnd, prev_title = _get_foreground_hwnd_and_title()
                await asyncio.to_thread(worker.app_open, app)
                app_low = app.lower().strip()
                deadline = time.perf_counter() + 2.5
                await asyncio.sleep(0.2)
                while time.perf_counter() < deadline:
                    cur_hwnd, cur_title = _get_foreground_hwnd_and_title()
                    if (cur_hwnd and cur_hwnd != prev_hwnd) or (app_low and app_low in cur_title.lower() and cur_title != prev_title):
                        await asyncio.sleep(0.15)
                        break
                    await asyncio.sleep(0.08)
                outputs.append(f"Launched app '{app}'.")
            if goal and not launch_only:
                hints = await _build_worker_hints(goal, args.get("extra_context", ""))
                report = await asyncio.to_thread(worker.work_structured, goal, hints)
                outputs.append(report.to_tool_text())
                return " ".join(outputs), report.status == "failed"
            if not app and not goal:
                return "Missing 'app' or 'goal'.", True
            if launch_only and goal:
                outputs.append("Stopped after launch (launch_only=True); goal was not executed.")
            return " ".join(outputs), False

        if name == "vault_search":
            category = args.get("category")
            include_eps = bool(args.get("include_episodes", False)) or (
                bool(category) and str(category).lower().startswith("episode")
            )
            hits = await asyncio.to_thread(
                hybrid_search,
                args.get("query", ""),
                5,
                include_eps,
                category,
                None,
                not local_model,
            )
            if not hits:
                return "No matching vault notes found.", False
            return "\n".join(f"- {h.format_compact()}" for h in hits), False

        if name == "vault_read":
            note = await asyncio.to_thread(read_note, args.get("note_id_or_title", ""))
            if not note:
                return f"Note '{args.get('note_id_or_title', '')}' not found.", True
            links_info = f"Links: {note['links']} | Backlinks: {note['backlinks']}"
            return f"{note['title']} ({note['path']})\n{links_info}\n\n{note['content'][:2500]}", False

        if name == "vault_upsert":
            fact = (args.get("fact") or "").strip()
            title = (args.get("title") or "Memory").strip()
            category = args.get("category", "preference")
            key_slot = (args.get("key_slot") or "").strip()
            scope = args.get("scope") or ["anna", "worker"]
            if not fact:
                return "Missing 'fact' to save.", True

            if category == "playbook":
                app_key = (args.get("app_key") or title).strip()
                path = await asyncio.to_thread(
                    save_playbook,
                    app_key=app_key,
                    instructions=fact,
                    match_terms=args.get("match_terms"),
                    verified=True,
                    replace=False,
                    embed=not local_model,
                )
                return f"Merged curated playbook '{app_key}' ({path.name if path else 'unchanged'}).", False

            await asyncio.to_thread(
                store_memory,
                text=fact,
                title=title,
                category=category,
                links=args.get("links") or [],
                key_slot=key_slot,
                scope=scope,
                source="user_explicit",
                embed=not local_model,
            )

            # Route personal/identity facts to Identity & Routine (Anna-only in MEMORY.md),
            # and worker-scoped preferences/workflows/entities to worker sections.
            low = (title + " " + fact + " " + key_slot).lower()
            is_worker = "worker" in [str(s).lower() for s in scope]
            if any(w in low for w in ("birthday", "user.", "name", "college", "routine", "identity")):
                await asyncio.to_thread(update_core_memory_section, "Identity & Routine", f"{title}: {fact}", key_slot)
            elif is_worker and category in ("preference", "workflow", "entity"):
                if category == "entity":
                    section = "Accounts & Aliases"
                elif any(w in low for w in ("path", "profile", "folder", "downloads", "dir")):
                    section = "Paths & Defaults"
                else:
                    section = "UI Preferences"
                await asyncio.to_thread(update_core_memory_section, section, f"{title}: {fact}", key_slot)

            return f"Saved memory '{title}' (scope={scope}).", False

        if name == "vault_forget":
            ok, msg, info = await asyncio.to_thread(forget_note, args.get("note_id_or_title", ""))
            if ok and info:
                await asyncio.to_thread(remove_core_memory_entry, info["title"], info["key_slot"])
            return msg, not ok

        if name == "playbook_review":
            msg = await asyncio.to_thread(
                review_pending_playbook,
                args.get("action", "list"),
                args.get("filename", ""),
                not local_model,
            )
            return msg, False

        return f"Unknown tool: {name}", True
    except Exception as e:
        return f"Error executing '{name}': {e}", True


# ─── Config & Main Streaming Entrypoint ──────────────────────────────────────

ai_client = genai.Client(api_key=os.getenv("GEMINI_KEY"))


async def generate_response_stream(
    user_input: str,
    model_name: str = "llama3.1",
    session: Optional[AgentSession] = None,
):
    active_session = session or _default_session
    current_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    search_query = _rewrite_search_query(user_input, active_session)

    try:
        hits = await asyncio.to_thread(
            hybrid_search,
            search_query,
            5,
            True,
            None,
            None,
            not local_model,
        )
    except Exception as e:
        print(f"Context retrieval error: {e}")
        hits = []

    core_memory = get_core_memory(max_chars=1400) or "None"
    core_hash = hashlib.sha256(core_memory.encode("utf-8")).hexdigest()[:12]
    playbooks_index = list_playbooks_summary()

    # For Gemini previous_interaction_id, only send Core Memory on turn 1 or when changed,
    # and skip already-injected note IDs so history doesn't bloat with stale duplicates.
    if not local_model and active_session.last_interaction_id:
        fresh_hits = [h for h in hits if h.note_id not in active_session.injected_note_ids]
        send_core = core_hash != active_session.last_core_hash
    else:
        fresh_hits = hits
        send_core = True

    core_keys = get_core_key_slots()
    fresh_hits = [
        h for h in fresh_hits
        if not (h.key_slot and h.key_slot.lower() in core_keys)
    ]

    for h in fresh_hits:
        active_session.injected_note_ids.add(h.note_id)
    active_session.last_core_hash = core_hash

    header_parts = [f"[Context | {current_time} | Playbooks: {playbooks_index}]"]
    if send_core:
        header_parts.append(f"Core Memory:\n{core_memory}")
    if fresh_hits:
        header_parts.append(
            "Retrieved Memory:\n" + "\n".join(f"- {h.format_compact(max_chars=300)}" for h in fresh_hits)
        )
    turn_input = "\n\n".join(header_parts) + f"\n\nUser: {user_input}"

    if local_model:
        url = "http://localhost:11434/api/chat"
        ollama_tools = _to_ollama_tools(ALL_TOOLS)
        messages = [
            {"role": "system", "content": STATIC_SYSTEM_INSTRUCTION},
            *active_session.ollama_history,
            {"role": "user", "content": turn_input},
        ]
        final_reply = ""
        tool_notes: list[str] = []

        async with httpx.AsyncClient(timeout=None) as client:
            for _ in range(5):
                payload = {
                    "model": model_name,
                    "messages": messages,
                    "tools": ollama_tools,
                    "stream": True,
                    "options": {"num_ctx": 8192},
                }
                tool_calls, assistant_content = [], ""
                async with client.stream("POST", url, json=payload) as response:
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if not line:
                            continue
                        data = json.loads(line)
                        msg = data.get("message", {})
                        if msg.get("content"):
                            assistant_content += msg["content"]
                            final_reply += msg["content"]
                            yield msg["content"]
                        if msg.get("tool_calls"):
                            tool_calls.extend(msg["tool_calls"])
                        if data.get("done"):
                            break

                if not tool_calls:
                    active_session.append_turn(user_input, final_reply, "; ".join(tool_notes))
                    return

                messages.append({"role": "assistant", "content": assistant_content, "tool_calls": tool_calls})
                for call in tool_calls:
                    fn = call.get("function", {})
                    fn_name = fn.get("name", "")
                    fn_args = fn.get("arguments", {})
                    if isinstance(fn_args, str):
                        try:
                            fn_args = json.loads(fn_args)
                        except Exception:
                            fn_args = {}
                    print(f"[Ollama Tool Call] {fn_name}({fn_args})")
                    tool_result, _ = await _execute_tool_call(fn_name, fn_args)
                    print(f"[Ollama Tool Result] {fn_name} -> {tool_result}")
                    tool_notes.append(f"{fn_name}: {tool_result[:80]}")
                    messages.append({"role": "tool", "tool_name": fn_name, "content": tool_result})
    else:
        start_time = time.perf_counter()
        try:
            create_kwargs = {
                "system_instruction": STATIC_SYSTEM_INSTRUCTION,
                "input": turn_input,
                "model": "gemini-3.5-flash-lite",
                "stream": True,
                "tools": ALL_TOOLS,
                "generation_config": {
                    "thinking_level": "minimal"
                },
            }
            if active_session.last_interaction_id:
                create_kwargs["previous_interaction_id"] = active_session.last_interaction_id
            response = await ai_client.aio.interactions.create(**create_kwargs)
        except Exception as e:
            if active_session.last_interaction_id:
                print(f"Previous interaction_id failed ({e}); resetting session.")
                active_session.last_interaction_id = None
                active_session.injected_note_ids.clear()
                active_session.last_core_hash = ""
                response = await ai_client.aio.interactions.create(
                    system_instruction=STATIC_SYSTEM_INSTRUCTION,
                    input=turn_input,
                    model="gemini-3.5-flash-lite",
                    stream=True,
                    tools=ALL_TOOLS,
                    generation_config={
                        "thinking_level": "minimal"
                    },
                )
            else:
                raise
        print(f"Response stream started in: {time.perf_counter() - start_time:.3f}s")

        tool_notes: list[str] = []
        final_reply = ""
        for _ in range(5):
            current_calls, tool_calls = {}, []
            interaction_id = None

            async for event in response:
                if event.event_type == "step.start" and event.step.type == "function_call":
                    raw_args = ""
                    if hasattr(event.step, "arguments") and event.step.arguments:
                        raw_args = (
                            json.dumps(event.step.arguments)
                            if isinstance(event.step.arguments, dict)
                            else event.step.arguments
                        )
                    current_calls[event.index] = {
                        "id": event.step.id, "name": event.step.name, "arguments": raw_args
                    }
                elif event.event_type == "step.delta":
                    if event.delta.type in ("arguments", "arguments_delta") and event.index in current_calls:
                        chunk = getattr(event.delta, "partial_arguments", None) or getattr(event.delta, "arguments", "") or ""
                        current_calls[event.index]["arguments"] += chunk
                    elif event.delta.type == "text":
                        final_reply += event.delta.text
                        yield event.delta.text
                elif event.event_type == "interaction.completed":
                    if hasattr(event, "interaction") and event.interaction and hasattr(event.interaction, "id"):
                        interaction_id = event.interaction.id
                    for call in current_calls.values():
                        try:
                            parsed_args = json.loads(call["arguments"]) if call["arguments"] else {}
                        except Exception:
                            parsed_args = {}
                        tool_calls.append({
                            "type": "function_call", "id": call["id"], "name": call["name"], "arguments": parsed_args
                        })

            if not tool_calls:
                if interaction_id:
                    active_session.last_interaction_id = interaction_id
                active_session.append_turn(user_input, final_reply, "; ".join(tool_notes))
                return

            tool_results = []
            for call in tool_calls:
                print(f"[Tool Call] {call['name']}({call.get('arguments', {})})")
                result_text, is_error = await _execute_tool_call(call["name"], call.get("arguments", {}))
                print(f"[Tool Result] {call['name']} -> {result_text}")
                tool_notes.append(f"{call['name']}: {result_text[:80]}")
                tool_results.append({
                    "type": "function_result",
                    "call_id": call["id"],
                    "name": call["name"],
                    "result": result_text,
                    "is_error": is_error,
                })

            if not interaction_id:
                print("[Gemini Tool Loop] Missing interaction_id; aborting follow-up to avoid orphaned tool_results.")
                active_session.append_turn(user_input, final_reply, "; ".join(tool_notes))
                return

            response = await ai_client.aio.interactions.create(
                previous_interaction_id=interaction_id,
                system_instruction=STATIC_SYSTEM_INSTRUCTION,
                input=tool_results,
                model="gemini-3.5-flash-lite",
                stream=True,
                tools=ALL_TOOLS,
                generation_config={
                    "thinking_level":"minimal"
                }
            )