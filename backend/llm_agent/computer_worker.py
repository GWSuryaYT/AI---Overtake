from collections import deque
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import List, Optional
import ctypes
import json
import os
import subprocess
import time
import webbrowser

import pyautogui
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image, ImageDraw
from pydantic import BaseModel, Field

from .computer_layer_perser import scan_desktop
from .memory_manager import get_worker_memory_pack, match_playbooks, record_worker_run
from .storage import hybrid_search
from .web_layer_perser import get_web_parser

_AGENT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(dotenv_path=_AGENT_DIR / ".env")
user32 = ctypes.windll.user32


# ─── Schemas ─────────────────────────────────────────────────────────────────

class ActionType(str, Enum):
    CLICK = "click"
    RIGHT_CLICK = "right_click"
    DOUBLE_CLICK = "double_click"
    TYPE = "type"
    CLEAR_AND_TYPE = "clear_and_type"
    PRESS_KEY = "press_key"
    HOT_KEY = "hot_key"
    SCROLL_UP = "scroll_up"
    SCROLL_DOWN = "scroll_down"
    OPEN_APP = "open_app"
    OPEN_WEBSITE = "open_website"
    WAIT = "wait"
    COMPLETE = "complete"


class TaskOutcome(str, Enum):
    COMPLETED = "completed"
    FALLBACK = "fallback"
    BLOCKED = "blocked"


class UIAction(BaseModel):
    thought: str = Field(description="Brief reasoning (1-2 lines)")
    action: ActionType = Field(description="Action to perform")
    element_id: Optional[int] = Field(
        default=None, description="ID from element list (preferred targeting method)"
    )
    box_2d: Optional[List[int]] = Field(
        default=None,
        description="[ymin,xmin,ymax,xmax] 0-1000. Use ONLY when target is visible but missing from element list",
    )
    text_to_type: Optional[str] = Field(default=None, description="Text for type/clear_and_type")
    key: Optional[str] = Field(default=None, description="Key for press_key")
    hot_key: Optional[str] = Field(default=None, description="Combo for hot_key (ctrl+a, alt+f4)")
    scroll_amount: Optional[int] = Field(default=None, description="Scroll clicks (default 500)")
    app_or_web_name: Optional[str] = Field(default=None, description="App name or full URL")
    wait_time: Optional[int] = Field(default=3, description="Seconds for wait action")
    memo: Optional[str] = Field(
        default=None,
        description="Optional short progress fact to remember for later turns in THIS task (e.g., 'WhatsApp logged in', 'Opened chat Mom')",
    )
    outcome: Optional[TaskOutcome] = Field(
        default=TaskOutcome.COMPLETED,
        description="When action='complete': 'completed', 'fallback' (e.g. login/QR screen), or 'blocked'",
    )
    learned_quirk: Optional[str] = Field(
        default=None,
        description="Optional ONE-line reusable app quirk/fix discovered during this task (staged for human review)",
    )


# ─── Session & Handoff Memory ────────────────────────────────────────────────

@dataclass
class WorkerSession:
    goal: str
    context_hints: str = ""
    # Stores (turn, short_desc, full_desc) tuples so popped milestones preserve their real turn!
    recent_actions: deque[tuple[int, str, str]] = field(default_factory=deque)
    milestones: list[tuple[int, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    quirks: list[str] = field(default_factory=list)
    recent_sigs: deque[str] = field(default_factory=lambda: deque(maxlen=6))
    last_app: str = ""
    last_url: str = ""
    last_elements_sig: str = ""
    noop_count: int = 0

    def record_turn(
        self,
        turn: int,
        action_sig: str,
        full_desc: str,
        short_desc: str,
        app_label: str,
        url: str,
        elements_sig: str,
        memo: Optional[str] = None,
        quirk: Optional[str] = None,
    ) -> None:
        self.last_app = app_label
        self.last_url = url

        if self.last_elements_sig and elements_sig == self.last_elements_sig:
            self.noop_count += 1
        else:
            self.noop_count = 0
        self.last_elements_sig = elements_sig

        self.recent_sigs.append(action_sig)

        self.recent_actions.append((turn, short_desc, full_desc))
        while len(self.recent_actions) > 4:
            old_turn, old_short, _ = self.recent_actions.popleft()
            self.milestones.append((old_turn, old_short))
            if len(self.milestones) > 12:
                self.milestones = self.milestones[-12:]

        if memo:
            clean = memo.strip()[:140]
            if clean and clean not in self.notes:
                self.notes.append(clean)
                if len(self.notes) > 20:
                    self.notes = self.notes[-20:]

        if quirk:
            clean_q = quirk.strip()[:220]
            if clean_q and clean_q not in self.quirks:
                self.quirks.append(clean_q)

    def _detect_cycle(self) -> Optional[str]:
        sigs = list(self.recent_sigs)
        if len(sigs) >= 2 and sigs[-1] == sigs[-2]:
            return f"repeated '{sigs[-1]}' consecutively"
        if len(sigs) >= 4 and sigs[-1] == sigs[-3] and sigs[-2] == sigs[-4]:
            return f"alternating loop '{sigs[-2]}' <-> '{sigs[-1]}'"
        return None

    def stuck_warning(self) -> str:
        warnings: list[str] = []
        cycle = self._detect_cycle()
        if cycle:
            warnings.append(
                f"WARNING: You are in a {cycle}. Try a different element, scroll, wait, box_2d, or stop with outcome='blocked'."
            )
        if self.noop_count >= 2:
            warnings.append(
                f"WARNING: Screen elements unchanged for {self.noop_count} consecutive turns. Your action may have had no effect."
            )
        return " ".join(warnings)

    def format_history(self) -> str:
        parts = []
        if self.notes:
            parts.append("Pinned task notes:\n" + "\n".join(f"- {n}" for n in self.notes))
        if self.milestones:
            parts.append("Earlier steps:\n" + "\n".join(f"{t}. {s}" for t, s in self.milestones))
        if self.recent_actions:
            parts.append("Recent steps:\n" + "\n".join(f"{t}. {f}" for t, _, f in self.recent_actions))
        warn = self.stuck_warning()
        if warn:
            parts.append(warn)
        return "\n\n".join(parts) if parts else "None"

    def all_key_actions(self) -> list[str]:
        return [
            *[f"{t}. {s}" for t, s in self.milestones],
            *[f"{t}. {f}" for t, _, f in self.recent_actions],
        ]


@dataclass
class WorkerReport:
    status: str
    summary: str
    steps: int
    final_app: str = ""
    final_url: str = ""
    learned_quirks: list[str] = field(default_factory=list)
    run_log_path: str = ""

    def to_tool_text(self) -> str:
        parts = [f"Status: {self.status} ({self.steps} turns)", self.summary]
        if self.final_app:
            parts.append(f"Active app/tab: {self.final_app}")
        if self.final_url:
            parts.append(f"URL: {self.final_url}")
        if self.learned_quirks:
            parts.append(f"Staged playbook draft: {'; '.join(self.learned_quirks)}")
        return " | ".join(parts)


# ─── Filter & Optimization Layer ─────────────────────────────────────────────

BLACKLISTED_NAMES = {
    "close", "minimize", "maximize", "restore", "restore down",
    "system menu bar", "system",
    "reload", "back", "forward", "new tab", "close tab",
    "browser back", "browser forward", "extensions", "profile",
    "downloads", "bookmark", "bookmarks", "customize and control google chrome",
    "chrome menu", "settings and more", "more tools", "tab search", "side panel",
    "start", "task view", "widgets", "copilot", "notification chevron",
    "show desktop", "show hidden icons", "clock", "network", "speakers", "volume",
}
BLACKLISTED_SUBSTRINGS = ("system tray", "running applications", "notification area")
TYPE_ULTRA_SHORT = {
    "Btn": "B", "Button": "B", "Edit": "E", "Menu": "M", "ListItem": "LI",
    "Check": "CK", "Radio": "R", "Combo": "CB", "Link": "L", "Tab": "T",
    "Tree": "TR", "SplitBtn": "SB",
}


def _get_foreground_window_name() -> str:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return buf.value.strip()


def _is_blacklisted(name: str) -> bool:
    clean = name.lower().strip()
    return clean in BLACKLISTED_NAMES or any(sub in clean for sub in BLACKLISTED_SUBSTRINGS)


def _type_text(text: str) -> None:
    """Type ASCII directly; use clipboard paste for Unicode/non-ASCII so characters aren't dropped."""
    if not text:
        return
    if text.isascii():
        pyautogui.write(text, interval=0.04)
        return
    pasted = False
    try:
        import pyperclip
        pyperclip.copy(text)
        pasted = True
    except Exception:
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $input"],
                input=text,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=3,
            )
            pasted = True
        except Exception:
            pass
    if pasted:
        pyautogui.hotkey("ctrl", "v")
    else:
        pyautogui.write(text.encode("ascii", "ignore").decode("ascii"), interval=0.04)


def filter_elements_for_prompt(raw_elements: list) -> tuple:
    fg_lower = _get_foreground_window_name().lower().strip()
    by_window = {}
    for el in raw_elements:
        by_window.setdefault(el["window"] or "Desktop", []).append(el)

    active_win_key = next(
        (wk for wk in by_window if wk.lower().strip() and (wk.lower().strip() in fg_lower or fg_lower in wk.lower().strip())),
        next(iter(by_window), None),
    )

    filtered, id_remap, background_windows = [], {}, []
    new_id = 0
    stats = {"raw": len(raw_elements), "blacklisted": 0, "background": 0}
    for win_key, win_elements in by_window.items():
        if win_key != active_win_key:
            background_windows.append(win_key)
            stats["background"] += len(win_elements)
            continue
        for el in win_elements:
            if _is_blacklisted(el["name"]):
                stats["blacklisted"] += 1
                continue
            el_copy = el.copy()
            el_copy["id"] = new_id
            el_copy["type"] = TYPE_ULTRA_SHORT.get(el["type"], el["type"][:2])
            el_copy["_original_id"] = el["id"]
            id_remap[new_id] = el["id"]
            filtered.append(el_copy)
            new_id += 1
    stats["filtered"] = len(filtered)
    return filtered, background_windows, active_win_key or "Active Window", id_remap, stats


def format_elements_for_prompt(filtered_elements: list, background_windows: list, active_window: str) -> str:
    lines = []
    if filtered_elements:
        lines.append(f"[{active_window}]")
        for el in filtered_elements:
            val_str = f' ="{el["value"]}"' if el.get("value") else ""
            lines.append(f'#{el["id"]} {el["type"]} "{el["name"]}"{val_str}')
    else:
        lines.append("No interactive elements detected in active window.")
    if background_windows:
        lines.append(f"\nOther open windows: {', '.join(background_windows)}")
    return "\n".join(lines)


# ─── Main Agent ──────────────────────────────────────────────────────────────

BASE_SYSTEM_INSTRUCTION = (
    "You are a desktop GUI automation agent. You receive:\n"
    "1. A raw screenshot for full visual context.\n"
    "2. Filtered interactive elements inside the ACTIVE window:\n"
    "   #ID Type \"Name\" =\"CurrentValue\"\n"
    "   Types: B=Button, E=Edit, M=Menu, LI=ListItem, CK=Checkbox, R=Radio, CB=ComboBox, L=Link, T=Tab\n\n"
    "TARGETING:\n"
    "- PREFER element_id whenever your target is listed.\n"
    "- Use box_2d [ymin,xmin,ymax,xmax] (0-1000) ONLY when visible in screenshot but missing from element list.\n"
    "- Do not provide both element_id and box_2d.\n\n"
    "NAVIGATION & TEXT:\n"
    "- Background windows are name-only. Switch with alt+tab, open_app, or open_website.\n"
    "- 'open_website' opens URLs directly; no need to open Chrome first.\n"
    "- Empty field -> 'type'. Wrong value -> 'clear_and_type'. Correct value -> leave alone.\n\n"
    "MEMORY & COMPLETION:\n"
    "- Follow any Core Preferences, Task Context & App Playbooks supplied in the prompt.\n"
    "- Use 'memo' to pin key facts across turns (e.g., profile selected, login verified).\n"
    "- Only call action='complete' when achieved (outcome='completed'), login/QR fallback hit (outcome='fallback'), or stuck (outcome='blocked').\n"
    "- Set 'learned_quirk' ONLY if you discovered a concrete, reusable UI fix/quirk for this app."
)


class computer_agent:
    def __init__(self):
        self.ai_client = genai.Client(api_key=os.getenv("GEMINI_KEY_PAID"))
        self.web_perser = get_web_parser()
        print("Initialized GEMINI client & Web Bridge Parser.")

    def _get_screenshot_for_llm(self):
        screenshot = pyautogui.screenshot()
        screenshot.save(_PROJECT_ROOT / "debug_screenshot.png")
        return screenshot

    def app_open(self, app: str):
        pyautogui.press("win")
        time.sleep(0.4)
        _type_text(app)
        pyautogui.press("enter", interval=0.1)

    def open_web(self, web: str):
        webbrowser.open(web)

    def work(self, goal: str, context_hints: str = "", max_turns: int = 20) -> str:
        """Backwards-compatible string wrapper."""
        return self.work_structured(goal, context_hints=context_hints, max_turns=max_turns).to_tool_text()

    def work_structured(self, goal: str, context_hints: str = "", max_turns: int = 20) -> WorkerReport:
        turn = 1
        consecutive_errors = 0
        final_status = "incomplete"
        final_summary = "Stopped before completion."
        session = WorkerSession(goal=goal, context_hints=context_hints)

        use_vectors = os.getenv("LOCAL_MODEL", "false").lower() not in ("1", "true", "yes")
        # Fetch scoped vault notes ONCE per task (skipping re-embedding on every turn)
        cached_notes = ""
        if not context_hints:
            include_eps = any(w in goal.lower() for w in ("retry", "again", "last time", "previous", "failed"))
            try:
                hits = hybrid_search(
                    query=goal,
                    ktop=3,
                    include_episodes=include_eps,
                    scope="worker",
                    use_vectors=use_vectors,
                    min_score=0.015,
                )
                if hits:
                    cached_notes = "\n".join(f"- {h.format_compact(max_chars=200)}" for h in hits)
            except Exception:
                cached_notes = ""
        last_pb_key: tuple[str, str] = ("", "")
        cached_playbooks = ""

        session_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        session_dir = _PROJECT_ROOT / "debug_logs" / time.strftime("%Y%m%d_%H%M%S")
        session_dir.mkdir(parents=True, exist_ok=True)
        print(f"Saving turn screenshots to: {session_dir}")

        try:
            print(f"Goal: {goal}")
            while turn <= max_turns:
                print(f"\n------------------ Turn: {turn}/{max_turns} ------------------")

                # ── STEP 1: Scan UI elements (Web Bridge or Desktop) ──
                fg_title = _get_foreground_window_name()
                is_chrome_active = "chrome" in fg_title.lower()
                if is_chrome_active and not self.web_perser.is_connected():
                    self.web_perser.wait_for_connection(timeout=5.0) #made it more so it wont fail

                is_web_mode = False
                current_url = ""
                if is_chrome_active and self.web_perser.is_connected():
                    self.web_perser.set_worker_status(True, f"Turn {turn}: Analyzing web page...")
                    raw_elements, _ = self.web_perser.scan_web()
                    if raw_elements:
                        is_web_mode = True
                        current_url = self.web_perser.last_active_tab.get("url") or ""
                    else:
                        raw_elements, _ = scan_desktop(max_depth=25)
                else:
                    raw_elements, _ = scan_desktop(max_depth=25)

                # ── STEP 2: Filter elements ──
                if is_web_mode:
                    filtered, id_remap = [], {}
                    for new_id, el in enumerate(raw_elements):
                        el_copy = el.copy()
                        el_copy["id"] = new_id
                        el_copy["type"] = TYPE_ULTRA_SHORT.get(el["type"], el["type"][:2])
                        el_copy["_original_id"] = el["id"]
                        id_remap[new_id] = el["id"]
                        filtered.append(el_copy)
                    active_win = self.web_perser.last_active_tab.get("title") or "Google Chrome"
                    bg_windows = [
                        f"Tab: {t['title']}" for t in self.web_perser.last_tabs_list
                        if not t.get("active") and t.get("title")
                    ]
                else:
                    filtered, bg_windows, active_win, id_remap, _ = filter_elements_for_prompt(raw_elements)

                raw_element_map = {el["id"]: el for el in raw_elements}
                session.last_app = active_win
                session.last_url = current_url

                # ── STEP 3: Unified scoped memory pack (cached notes & playbooks per window/URL) ──
                pb_key = (fg_title or active_win, current_url)
                if pb_key != last_pb_key:
                    cached_playbooks = match_playbooks(
                        app_title=fg_title or active_win,
                        url=current_url,
                        goal=goal,
                        max_chars=1100,
                    )
                    last_pb_key = pb_key
                memory_section = get_worker_memory_pack(
                    goal=goal,
                    app_title=fg_title or active_win,
                    url=current_url,
                    extra_context=context_hints,
                    max_tokens=700,
                    use_vectors=use_vectors,
                    cached_notes=cached_notes,
                    cached_playbooks=cached_playbooks,
                )

                # ── STEP 4: Screenshot + prompt ──
                full_screenshot = self._get_screenshot_for_llm()
                element_text = format_elements_for_prompt(filtered, bg_windows, active_win)
                el_fingerprint = tuple((e["type"], e["name"][:24], (e.get("value") or "")[:24]) for e in filtered[:25])
                elements_sig = f"{active_win}|{current_url}|{hash(el_fingerprint)}"

                prompt_text = (
                    f"Goal: {goal}\n"
                    f"Turn: {turn}/{max_turns}\n"
                    f"Active URL: {current_url or 'N/A'}\n\n"
                    f"{memory_section}\n\n"
                    f"Session History:\n{session.format_history()}\n\n"
                    f"Elements:\n{element_text}\n\n"
                    f"Next action?"
                )

                start_time = time.perf_counter()
                results = self.ai_client.models.generate_content(
                    model="gemini-3.1-flash-lite",
                    contents=[prompt_text, full_screenshot],
                    config=types.GenerateContentConfig(
                        system_instruction=BASE_SYSTEM_INSTRUCTION,
                        response_mime_type="application/json",
                        response_schema=UIAction,
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                        max_output_tokens=400,
                    ),
                )
                print(f"Response in: {time.perf_counter() - start_time:.2f}s")

                session_tokens["input_tokens"] += results.usage_metadata.prompt_token_count
                session_tokens["output_tokens"] += results.usage_metadata.candidates_token_count
                session_tokens["total_tokens"] += results.usage_metadata.total_token_count

                try:
                    command = UIAction.model_validate_json(results.text)
                    consecutive_errors = 0
                    print(f"Executing: {command.action.value.upper()} -> {command.thought}")
                    if is_web_mode:
                        self.web_perser.set_worker_status(True, f"Turn {turn}: {command.action.value.upper()}")
                except Exception as parse_error:
                    print(f"Parse error: {parse_error}\nRaw: {results.text[:200]}")
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        final_status, final_summary = "failed", "Repeated JSON parse errors."
                        break
                    turn += 1
                    continue

                # ── Record action into rolling WorkerSession ──
                orig_id = id_remap.get(command.element_id) if command.element_id is not None else None
                el_info = raw_element_map.get(orig_id) if orig_id is not None else None
                target_label = ""
                if command.element_id is not None:
                    target_label = f'#{command.element_id}({el_info["name"][:20]})' if el_info else f"#{command.element_id}"
                elif command.box_2d:
                    target_label = f"@{command.box_2d}"

                extra = ""
                if command.action in (ActionType.TYPE, ActionType.CLEAR_AND_TYPE) and command.text_to_type:
                    extra = f' "{command.text_to_type[:35]}"'
                elif command.action in (ActionType.OPEN_APP, ActionType.OPEN_WEBSITE) and command.app_or_web_name:
                    extra = f' "{command.app_or_web_name}"'
                elif command.hot_key:
                    extra = f" [{command.hot_key}]"
                elif command.key:
                    extra = f" [{command.key}]"

                short_desc = f"{command.action.value} {target_label}{extra}".strip()
                clean_thought = (command.thought or "").strip().replace("\n", " ")
                full_desc = f"{short_desc} | {clean_thought}"

                session.record_turn(
                    turn=turn,
                    action_sig=short_desc,
                    full_desc=full_desc,
                    short_desc=short_desc,
                    app_label=active_win,
                    url=current_url,
                    elements_sig=elements_sig,
                    memo=command.memo,
                    quirk=command.learned_quirk,
                )
                self._save_debug_screenshot(command, id_remap, raw_element_map, full_screenshot, turn, session_dir)

                # ── Execution Router (prefer DOM bridge in web mode, fallback to pyautogui) ──
                target_x, target_y = None, None
                if el_info:
                    target_x, target_y = el_info["center_x"], el_info["center_y"]
                elif command.box_2d and len(command.box_2d) == 4:
                    ymin, xmin, ymax, xmax = command.box_2d
                    screen_w, screen_h = pyautogui.size()
                    target_x = max(0, min(int(((xmin + xmax) / 2 / 1000) * screen_w), screen_w - 1))
                    target_y = max(0, min(int(((ymin + ymax) / 2 / 1000) * screen_h), screen_h - 1))

                if command.action in (
                    ActionType.CLICK, ActionType.TYPE, ActionType.CLEAR_AND_TYPE,
                    ActionType.RIGHT_CLICK, ActionType.DOUBLE_CLICK,
                ):
                    if target_x is None or target_y is None:
                        consecutive_errors += 1
                        if consecutive_errors >= 3:
                            final_status, final_summary = "failed", "Repeated invalid targets."
                            break
                        turn += 1
                        continue

                    dom_handled = False
                    if is_web_mode and orig_id is not None:
                        try:
                            if command.action == ActionType.CLICK:
                                resp = self.web_perser.click_element(orig_id)
                                dom_handled = resp.get("status") == "success"
                            elif command.action in (ActionType.TYPE, ActionType.CLEAR_AND_TYPE) and command.text_to_type:
                                resp = self.web_perser.fill_element(
                                    orig_id,
                                    command.text_to_type,
                                    clear=(command.action == ActionType.CLEAR_AND_TYPE),
                                )
                                dom_handled = resp.get("status") == "success"
                        except Exception:
                            dom_handled = False

                    if not dom_handled:
                        pyautogui.moveTo(target_x, target_y, duration=0.1)
                        if command.action == ActionType.CLICK:
                            pyautogui.click(); pyautogui.sleep(0.3)
                        elif command.action == ActionType.RIGHT_CLICK:
                            pyautogui.rightClick(); pyautogui.sleep(0.3)
                        elif command.action == ActionType.DOUBLE_CLICK:
                            pyautogui.doubleClick(); pyautogui.sleep(0.3)
                        elif command.action == ActionType.TYPE:
                            pyautogui.click(); pyautogui.sleep(0.2)
                            _type_text(command.text_to_type or "")
                        elif command.action == ActionType.CLEAR_AND_TYPE:
                            pyautogui.click(); pyautogui.sleep(0.1)
                            pyautogui.hotkey("ctrl", "a"); pyautogui.sleep(0.05)
                            pyautogui.press("delete"); pyautogui.sleep(0.1)
                            _type_text(command.text_to_type or "")
                elif command.action == ActionType.PRESS_KEY and command.key:
                    pyautogui.press(command.key.lower().strip()); pyautogui.sleep(0.3)
                elif command.action == ActionType.HOT_KEY and command.hot_key:
                    keys = [k.strip().lower() for k in command.hot_key.replace(",", "+").split("+")]
                    pyautogui.hotkey(*keys); pyautogui.sleep(0.3)
                elif command.action == ActionType.SCROLL_UP:
                    if is_web_mode:
                        try:
                            self.web_perser.scroll("up", command.scroll_amount or 450)
                        except Exception:
                            pyautogui.scroll(command.scroll_amount or 500)
                    else:
                        pyautogui.scroll(command.scroll_amount or 500)
                    pyautogui.sleep(0.4)
                elif command.action == ActionType.SCROLL_DOWN:
                    if is_web_mode:
                        try:
                            self.web_perser.scroll("down", command.scroll_amount or 450)
                        except Exception:
                            pyautogui.scroll(-(command.scroll_amount or 500))
                    else:
                        pyautogui.scroll(-(command.scroll_amount or 500))
                    pyautogui.sleep(0.4)
                elif command.action == ActionType.OPEN_APP and command.app_or_web_name:
                    self.app_open(command.app_or_web_name); time.sleep(3)
                elif command.action == ActionType.OPEN_WEBSITE and command.app_or_web_name:
                    self.open_web(command.app_or_web_name); time.sleep(3)
                elif command.action == ActionType.WAIT:
                    time.sleep(command.wait_time or 3)
                elif command.action == ActionType.COMPLETE:
                    if self.web_perser.is_connected():
                        self.web_perser.set_worker_status(False)
                    final_status = (command.outcome or TaskOutcome.COMPLETED).value
                    final_summary = command.thought
                    break

                time.sleep(1.5)
                turn += 1
            else:
                final_status = "failed"
                final_summary = f"Reached max_turns ({max_turns}) without completing."

        except KeyboardInterrupt:
            final_status, final_summary = "interrupted", "Interrupted by user."
        except Exception as e:
            final_status, final_summary = "failed", f"Error during computer task: {e}"
        finally:
            if hasattr(self, "web_perser") and self.web_perser.is_connected():
                self.web_perser.set_worker_status(False)

            in_cost = session_tokens["input_tokens"] / 1_000_000 * 0.25
            out_cost = session_tokens["output_tokens"] / 1_000_000 * 1.50
            with open(_PROJECT_ROOT / "spending_data.json", "a", encoding="utf-8") as f:
                f.write(json.dumps({
                    "goal": goal, "turns": turn, "status": final_status,
                    "input_tokens": session_tokens["input_tokens"],
                    "output_tokens": session_tokens["output_tokens"],
                    "total_session_cost": in_cost + out_cost,
                    "timestamp": time.time(),
                }) + "\n")

            print("\n=== Session Summary ===")
            print(f"Status: {final_status} | Turns: {turn}")
            print(f"Total tokens: {session_tokens['input_tokens']} in / {session_tokens['output_tokens']} out")
            print(f"Estimated cost: ${in_cost + out_cost:.6f}")

        # Always persist episodic summary + any quirks collected before completion/crash
        run_path = ""
        try:
            saved = record_worker_run(
                goal=goal,
                status=final_status,
                summary=final_summary,
                steps=min(turn, max_turns),
                final_app=session.last_app,
                final_url=session.last_url,
                key_actions=session.all_key_actions(),
                learned_quirks=session.quirks,
                embed=use_vectors,
            )
            run_path = str(saved)
        except Exception as e:
            print(f"Failed to record worker run: {e}")

        return WorkerReport(
            status=final_status,
            summary=final_summary,
            steps=min(turn, max_turns),
            final_app=session.last_app,
            final_url=session.last_url,
            learned_quirks=list(session.quirks),
            run_log_path=run_path,
        )

    def _save_debug_screenshot(self, command: UIAction, id_remap: dict, raw_element_map: dict, screenshot: Image.Image, turn: int, session_dir: Path):
        try:
            draw = ImageDraw.Draw(screenshot)
            if command.element_id is not None:
                orig_id = id_remap.get(command.element_id)
                if orig_id is not None and orig_id in raw_element_map:
                    x1, y1, x2, y2 = raw_element_map[orig_id]["rect"]
                    draw.rectangle([x1, y1, x2, y2], outline="red", width=3)
            elif command.box_2d and len(command.box_2d) == 4:
                ymin, xmin, ymax, xmax = command.box_2d
                draw.rectangle(
                    [(xmin / 1000) * screenshot.width, (ymin / 1000) * screenshot.height,
                     (xmax / 1000) * screenshot.width, (ymax / 1000) * screenshot.height],
                    outline="red", width=3,
                )
            screenshot.save(session_dir / f"turn_{turn:02d}_{command.action.value}.png")
            screenshot.save(session_dir / "latest_turn.png")
        except Exception as e:
            print(f"Debug screenshot error: {e}")


if __name__ == "__main__":
    obj = computer_agent()
    print("Starting in 3sec please close the vscode window.")
    time.sleep(3)
    obj.work("")
