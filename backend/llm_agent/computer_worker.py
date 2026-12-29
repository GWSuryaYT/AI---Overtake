from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import List, Optional
import ctypes
import webbrowser

import pyautogui
from dotenv import load_dotenv
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageGrab
from pydantic import BaseModel, Field

if not __package__:
    import sys

    _backend_dir = str(Path(__file__).resolve().parents[1])
    if _backend_dir not in sys.path:
        sys.path.insert(0, _backend_dir)
    __package__ = "llm_agent"

from .computer_layer_perser import scan_desktop
from .memory_manager import get_worker_memory_pack, match_playbooks, record_worker_run
from .storage import hybrid_search
from .web_layer_perser import get_web_parser

try:
    import mss  # type: ignore
    _HAS_MSS = True
except ImportError:
    mss = None
    _HAS_MSS = False

try:
    import pyperclip
    _HAS_PYPERCLIP = True
except ImportError:
    pyperclip = None
    _HAS_PYPERCLIP = False

# Strip PyAutoGUI's default 0.1s post-call pause for maximum local input speed
pyautogui.PAUSE = 0.0

_AGENT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(dotenv_path=_AGENT_DIR / ".env")
user32 = ctypes.windll.user32

_tls = threading.local()

_VISUAL_GOAL_KEYWORDS = (
    "red button", "green button", "blue button", "color", "colour",
    "qr", "qr code", "icon", "chart", "graph", "image", "picture",
    "photo", "captcha", "logo", "avatar", "thumbnail",
)

# ─── Background Non-Blocking Disk Writer ─────────────────────────────────────

_bg_queue: "queue.Queue[Optional[tuple]]" = queue.Queue()
_bg_thread_lock = threading.Lock()
_bg_thread: Optional[threading.Thread] = None


def _bg_writer_loop() -> None:
    while True:
        item = _bg_queue.get()
        if item is None:
            _bg_queue.task_done()
            break
        kind = item[0]
        try:
            if kind == "screenshot":
                _, img, rect_to_draw, out_path = item
                if rect_to_draw is not None:
                    draw = ImageDraw.Draw(img)
                    draw.rectangle(rect_to_draw, outline="red", width=3)
                img.save(out_path)
            elif kind == "spending":
                _, path, payload_line = item
                with open(path, "a", encoding="utf-8") as f:
                    f.write(payload_line + "\n")
        except Exception as e:
            print(f"[BG Writer] Error ({kind}): {e}")
        finally:
            _bg_queue.task_done()


def _ensure_bg_writer() -> None:
    global _bg_thread
    if _bg_thread is not None and _bg_thread.is_alive():
        return
    with _bg_thread_lock:
        if _bg_thread is None or not _bg_thread.is_alive():
            _bg_thread = threading.Thread(
                target=_bg_writer_loop, name="WorkerBGWriter", daemon=True
            )
            _bg_thread.start()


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


class StepAction(BaseModel):
    action: ActionType = Field(description="Action to perform")
    element_id: Optional[int] = Field(
        default=None, description="ID from element list (preferred targeting method)"
    )
    box_2d: Optional[List[int]] = Field(
        default=None,
        description="[ymin,xmin,ymax,xmax] 0-1000. Use ONLY when screenshot is attached and target is missing from element list",
    )
    text_to_type: Optional[str] = Field(default=None, description="Text for type/clear_and_type")
    submit: bool = Field(
        default=False,
        description="Set true on type/clear_and_type to submit immediately (Enter/form submit)",
    )
    key: Optional[str] = Field(default=None, description="Key for press_key")
    hot_key: Optional[str] = Field(default=None, description="Combo for hot_key (ctrl+a, alt+f4)")
    scroll_amount: Optional[int] = Field(default=None, description="Scroll clicks (default 450)")
    app_or_web_name: Optional[str] = Field(default=None, description="App name or full URL")
    wait_time: Optional[float] = Field(default=0.8, description="Seconds for wait action")


class UIAction(BaseModel):
    # actions FIRST so JSON decodes the action before prose tokens
    actions: List[StepAction] = Field(
        description="1-5 deterministic steps to execute in sequence on the CURRENT screen."
    )
    need_screenshot: bool = Field(
        default=False,
        description="Set true ONLY if icons, layout, QR code, CAPTCHA, or canvas content need visual inspection next turn.",
    )
    memo: Optional[str] = Field(
        default=None,
        description="Optional short progress fact to remember for later turns in THIS task",
    )
    outcome: Optional[TaskOutcome] = Field(
        default=TaskOutcome.COMPLETED,
        description="When action='complete': 'completed', 'fallback' (e.g. login/QR screen), or 'blocked'",
    )
    learned_quirk: Optional[str] = Field(
        default=None,
        description="Optional ONE-line reusable app quirk/fix discovered during this task",
    )
    thought: str = Field(default="", description="Short 3-8 word summary")


# ─── Session & Handoff Memory ────────────────────────────────────────────────

@dataclass
class WorkerSession:
    goal: str
    context_hints: str = ""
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


# ─── Window, Screen & Filter Utilities ───────────────────────────────────────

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


def _get_foreground_hwnd_and_title() -> tuple[int, str]:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return 0, ""
    buf = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buf, 512)
    return hwnd, buf.value.strip()


def _get_foreground_window_name() -> str:
    return _get_foreground_hwnd_and_title()[1]


def _capture_screen_pil() -> Image.Image:
    """Fast thread-safe screen grab (uses thread-local mss if available, else ImageGrab)."""
    if _HAS_MSS:
        sct = getattr(_tls, "mss_instance", None)
        if sct is None:
            sct = mss.mss()
            _tls.mss_instance = sct
        mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
        raw = sct.grab(mon)
        return Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    return ImageGrab.grab()


def _sample_screen_hash() -> str:
    """Tiny low-cost pixel hash for desktop settle polling."""
    try:
        if _HAS_MSS:
            sct = getattr(_tls, "mss_instance", None)
            if sct is None:
                sct = mss.mss()
                _tls.mss_instance = sct
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            raw = sct.grab(mon)
            # Sample stride bytes directly without full PIL conversion/resize
            data = raw.bgra
            return hashlib.blake2b(data[::4096], digest_size=8).hexdigest()
        img = ImageGrab.grab().resize((64, 36), Image.Resampling.NEAREST)
        return hashlib.blake2b(img.tobytes(), digest_size=8).hexdigest()
    except Exception:
        return ""


def _encode_jpeg_bytes(img: Image.Image, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    if img.mode != "RGB":
        img = img.convert("RGB")
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def _is_blacklisted(name: str) -> bool:
    clean = name.lower().strip()
    return clean in BLACKLISTED_NAMES or any(sub in clean for sub in BLACKLISTED_SUBSTRINGS)


def _type_text(text: str) -> None:
    """Fast typing: short ASCII uses interval=0.0; longer or non-ASCII uses clipboard paste."""
    if not text:
        return
    if text.isascii() and len(text) <= 8:
        pyautogui.write(text, interval=0.0)
        return
    pasted = False
    if _HAS_PYPERCLIP:
        try:
            pyperclip.copy(text)
            pasted = True
        except Exception:
            pass
    if not pasted:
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
        pyautogui.write(text.encode("ascii", "ignore").decode("ascii"), interval=0.0)


def filter_elements_for_prompt(raw_elements: list) -> tuple:
    """Keeps visible hit-tested elements from ALL open windows (multi-window / split-screen aware)."""
    fg_lower = _get_foreground_window_name().lower().strip()
    by_window: dict[str, list] = {}
    for el in raw_elements:
        by_window.setdefault(el["window"] or "Desktop", []).append(el)

    active_win_key = None
    if fg_lower:
        active_win_key = next(
            (
                wk for wk in by_window
                if wk.lower().strip() and (wk.lower().strip() in fg_lower or fg_lower in wk.lower().strip())
            ),
            None,
        )
    if active_win_key is None:
        active_win_key = next(iter(by_window), None)

    filtered, id_remap, secondary_windows = [], {}, []
    new_id = 0
    stats = {"raw": len(raw_elements), "blacklisted": 0, "windows": len(by_window)}

    # Place active window first for clarity
    ordered_keys = []
    if active_win_key in by_window:
        ordered_keys.append(active_win_key)
    for wk in by_window:
        if wk != active_win_key:
            ordered_keys.append(wk)

    for win_key in ordered_keys:
        win_kept = 0
        for el in by_window[win_key]:
            if _is_blacklisted(el["name"]):
                stats["blacklisted"] += 1
                continue
            el_copy = el.copy()
            el_copy["id"] = new_id
            el_copy["type"] = TYPE_ULTRA_SHORT.get(el["type"], el["type"][:2])
            el_copy["_original_id"] = el["id"]
            el_copy["_win_key"] = win_key
            el_copy["_is_active_win"] = (win_key == active_win_key)
            id_remap[new_id] = el["id"]
            filtered.append(el_copy)
            new_id += 1
            win_kept += 1
        if win_key != active_win_key and win_kept > 0:
            secondary_windows.append(win_key)

    stats["filtered"] = len(filtered)
    return filtered, secondary_windows, active_win_key or "Active Window", id_remap, stats


def format_elements_for_prompt(
    filtered_elements: list,
    background_windows: list,
    active_window: str,
    is_web_mode: bool = False,
) -> str:
    lines = []
    if filtered_elements:
        if is_web_mode:
            lines.append(f"[{active_window} (active)]")
            for el in filtered_elements:
                val_str = f' ="{el["value"]}"' if el.get("value") else ""
                lines.append(f'#{el["id"]} {el["type"]} "{el["name"]}"{val_str}')
        else:
            grouped: dict[str, list] = {}
            win_active: dict[str, bool] = {}
            for el in filtered_elements:
                wk = el.get("_win_key") or active_window
                grouped.setdefault(wk, []).append(el)
                win_active[wk] = bool(el.get("_is_active_win", wk == active_window))
            for wk, els in grouped.items():
                tag = "active" if win_active.get(wk) else "visible"
                lines.append(f"[{wk} ({tag})]")
                for el in els:
                    val_str = f' ="{el["value"]}"' if el.get("value") else ""
                    lines.append(f'#{el["id"]} {el["type"]} "{el["name"]}"{val_str}')
    else:
        lines.append("No interactive elements detected in visible windows.")
    if is_web_mode and background_windows:
        lines.append(f"\nOther open tabs: {', '.join(background_windows)}")
    return "\n".join(lines)


# ─── Prompt Templates ────────────────────────────────────────────────────────

_SYSTEM_BASE_HEADER_VISION = (
    "You are a desktop GUI automation agent. You receive:\n"
    "1. A raw screenshot for full visual context.\n"
    "2. Filtered interactive elements from visible window(s):\n"
    "   #ID Type \"Name\" =\"CurrentValue\"\n"
    "   Types: B=Button, E=Edit, M=Menu, LI=ListItem, CK=Checkbox, R=Radio, CB=ComboBox, L=Link, T=Tab\n\n"
    "TARGETING:\n"
    "- PREFER element_id whenever your target is listed.\n"
    "- Use box_2d [ymin,xmin,ymax,xmax] (0-1000) ONLY when visible in screenshot but missing from element list.\n"
    "- Do not provide both element_id and box_2d.\n\n"
)

_SYSTEM_BASE_HEADER_TEXT = (
    "You are a desktop GUI automation agent. You receive:\n"
    "No screenshot attached this turn (fast text mode). Do not emit box_2d; set need_screenshot=true if you need to see the screen.\n"
    "Filtered interactive elements from visible window(s):\n"
    "   #ID Type \"Name\" =\"CurrentValue\"\n"
    "   Types: B=Button, E=Edit, M=Menu, LI=ListItem, CK=Checkbox, R=Radio, CB=ComboBox, L=Link, T=Tab\n\n"
    "TARGETING:\n"
    "- Use element_id from the element list.\n"
    "- Do NOT emit box_2d in text mode. If visual cues (icons, QR, CAPTCHA, colors, layout) are required, set need_screenshot=true.\n\n"
)

_SYSTEM_BASE_RULES = (
    "PREMOVES / BATCHING:\n"
    "- Return 1-5 deterministic steps in 'actions' using ONLY elements already on screen (e.g., click search -> type -> press enter, or fill multiple fields).\n"
    "- Set submit=true on type/clear_and_type to submit immediately.\n"
    "- NEVER guess future dropdown IDs after a search, and do not chain irreversible actions (send/delete/pay) after unverified navigation.\n\n"
    "NAVIGATION & TEXT:\n"
    "- Secondary visible windows show their clickable elements directly.\n"
    "- 'open_website' opens URLs directly; no need to open Chrome first.\n"
    "- Empty field -> 'type'. Wrong value -> 'clear_and_type'. Correct value -> leave alone.\n\n"
    "MEMORY & COMPLETION:\n"
    "- Follow any Core Preferences, Task Context & App Playbooks supplied in the prompt.\n"
    "- Use 'memo' to pin key facts across turns (e.g., profile selected, login verified).\n"
    "- Only call action='complete' when achieved (outcome='completed'), login/QR fallback hit (outcome='fallback'), or stuck (outcome='blocked').\n"
    "- Set 'learned_quirk' ONLY if you discovered a concrete, reusable UI fix/quirk for this app."
)

SYSTEM_INSTRUCTION_VISION = _SYSTEM_BASE_HEADER_VISION + _SYSTEM_BASE_RULES
SYSTEM_INSTRUCTION_TEXT = _SYSTEM_BASE_HEADER_TEXT + _SYSTEM_BASE_RULES


# ─── Main Agent ──────────────────────────────────────────────────────────────

class computer_agent:
    def __init__(self):
        self.ai_client = genai.Client(api_key=os.getenv("GEMINI_KEY_PAID"))
        self.web_perser = get_web_parser()
        _ensure_bg_writer()
        print("Initialized GEMINI client & Web Bridge Parser.")

    def _get_screenshot_for_llm(self) -> Image.Image:
        return _capture_screen_pil()

    def app_open(self, app: str):
        pyautogui.press("win")
        time.sleep(0.25)
        _type_text(app)
        pyautogui.press("enter")

    def open_web(self, web: str, is_web_mode: bool = False):
        if is_web_mode and self.web_perser.is_connected():
            try:
                resp = self.web_perser.navigate(web)
                if resp.get("status") == "success":
                    return
            except Exception:
                pass
        webbrowser.open(web)

    def _should_attach_screenshot(
        self,
        goal: str,
        filtered: list,
        session: WorkerSession,
        force_next_shot: bool,
        had_error_or_abort: bool,
    ) -> tuple[bool, Optional[types.PartMediaResolutionLevel]]:
        """Hybrid screenshot policy: text-only by default, attach LOW res on triggers, escalate on repeats."""
        goal_low = goal.lower()
        visual_goal = any(kw in goal_low for kw in _VISUAL_GOAL_KEYWORDS)
        cycle_hit = session._detect_cycle() is not None

        needs_shot = (
            force_next_shot
            or had_error_or_abort
            or cycle_hit
            or session.noop_count >= 1
            or len(filtered) < 3
            or visual_goal
        )
        if not needs_shot:
            return False, None

        escalate = session.noop_count >= 2 or (force_next_shot and getattr(self, "_prev_turn_requested_shot", False))
        level = (
            types.PartMediaResolutionLevel.MEDIA_RESOLUTION_MEDIUM
            if escalate
            else types.PartMediaResolutionLevel.MEDIA_RESOLUTION_LOW
        )
        return True, level

    def _wait_for_settle_web(
        self,
        pre_state: Optional[dict],
        grace_s: float = 0.08,
        max_wait_s: float = 1.2,
        expect_nav: bool = False,
    ) -> None:
        time.sleep(grace_s)
        start = time.perf_counter()
        deadline = start + max_wait_s
        last_sig = None
        stable_since: Optional[float] = None
        saw_change = False
        pre_url = (pre_state or {}).get("url")
        pre_title = (pre_state or {}).get("title")
        pre_mut = (pre_state or {}).get("lastMutationAt")
        pre_scroll = (pre_state or {}).get("scrollY")

        while time.perf_counter() < deadline:
            cur = self.web_perser.get_page_state(timeout=0.35)
            if not cur:
                # Tab is unloading/navigating or renderer is busy: WAIT, don't break!
                saw_change = True
                last_sig = None
                stable_since = None
                time.sleep(0.12)
                continue

            cur_url = cur.get("url")
            cur_title = cur.get("title")
            cur_mut = cur.get("lastMutationAt")
            cur_scroll = cur.get("scrollY")
            ready = cur.get("readyState")

            if pre_state and (
                cur_url != pre_url
                or cur_title != pre_title
                or cur_mut != pre_mut
                or cur_scroll != pre_scroll
            ):
                saw_change = True

            cur_sig = (cur_url, cur_title, cur_mut, cur_scroll, ready)
            now = time.perf_counter()
            if cur_sig == last_sig:
                if stable_since is None:
                    stable_since = now
                min_wait = 0.55 if expect_nav and not saw_change else 0.18
                if ready == "complete" and (now - stable_since) >= 0.12 and (saw_change or (now - start) >= min_wait):
                    break
            else:
                last_sig = cur_sig
                stable_since = None
            time.sleep(0.08)

    def _wait_for_settle_desktop(
        self,
        pre_hwnd: int,
        pre_title: str,
        pre_hash: str,
        grace_s: float = 0.07,
        max_wait_s: float = 0.85,
    ) -> None:
        time.sleep(grace_s)
        deadline = time.perf_counter() + max_wait_s
        last_sig = None
        stable_since: Optional[float] = None
        saw_change = False

        while time.perf_counter() < deadline:
            cur_hwnd, cur_title = _get_foreground_hwnd_and_title()
            cur_hash = _sample_screen_hash()
            if cur_hwnd != pre_hwnd or cur_title != pre_title or (pre_hash and cur_hash and cur_hash != pre_hash):
                saw_change = True

            cur_sig = (cur_hwnd, cur_title, cur_hash)
            now = time.perf_counter()
            if cur_sig == last_sig:
                if stable_since is None:
                    stable_since = now
                if (now - stable_since) >= 0.10 and (saw_change or (now - (deadline - max_wait_s)) >= 0.16):
                    break
            else:
                last_sig = cur_sig
                stable_since = None
            time.sleep(0.065)

    def _wait_for_window_or_tab(
        self,
        prev_hwnd: int,
        prev_title: str,
        target_hint: str = "",
        is_web: bool = False,
        prev_url: str = "",
        max_wait_s: float = 2.5,
    ) -> None:
        hint_low = (target_hint or "").lower().strip()
        deadline = time.perf_counter() + max_wait_s
        time.sleep(0.2)
        while time.perf_counter() < deadline:
            if is_web and self.web_perser.is_connected():
                st = self.web_perser.get_page_state(timeout=0.25)
                if st and st.get("url") and st.get("url") != prev_url and st.get("readyState") in ("interactive", "complete"):
                    time.sleep(0.12)
                    return
            cur_hwnd, cur_title = _get_foreground_hwnd_and_title()
            if (cur_hwnd and cur_hwnd != prev_hwnd) or (hint_low and hint_low in cur_title.lower() and cur_title != prev_title):
                time.sleep(0.15)
                return
            time.sleep(0.08)

    def work(self, goal: str, context_hints: str = "", max_turns: int = 20) -> str:
        """Backwards-compatible string wrapper."""
        return self.work_structured(goal, context_hints=context_hints, max_turns=max_turns).to_tool_text()

    def _execute_single_step(
        self,
        step: StepAction,
        is_web_mode: bool,
        id_remap: dict,
        raw_element_map: dict,
        force_os_click: bool = False,
    ) -> tuple[bool, bool, str]:
        """Executes one StepAction. Returns (ok, used_dom, short_label)."""
        orig_id = id_remap.get(step.element_id) if step.element_id is not None else None
        el_info = raw_element_map.get(orig_id) if orig_id is not None else None

        target_label = ""
        if step.element_id is not None:
            target_label = f'#{step.element_id}({el_info["name"][:20]})' if el_info else f"#{step.element_id}"
        elif step.box_2d:
            target_label = f"@{step.box_2d}"

        extra = ""
        if step.action in (ActionType.TYPE, ActionType.CLEAR_AND_TYPE) and step.text_to_type:
            extra = f' "{step.text_to_type[:35]}"' + (" [enter]" if step.submit else "")
        elif step.action in (ActionType.OPEN_APP, ActionType.OPEN_WEBSITE) and step.app_or_web_name:
            extra = f' "{step.app_or_web_name}"'
        elif step.hot_key:
            extra = f" [{step.hot_key}]"
        elif step.key:
            extra = f" [{step.key}]"
        short_desc = f"{step.action.value} {target_label}{extra}".strip()

        target_x, target_y = None, None
        if el_info:
            target_x, target_y = el_info["center_x"], el_info["center_y"]
        elif step.box_2d and len(step.box_2d) == 4:
            ymin, xmin, ymax, xmax = step.box_2d
            screen_w, screen_h = pyautogui.size()
            target_x = max(0, min(int(((xmin + xmax) / 2 / 1000) * screen_w), screen_w - 1))
            target_y = max(0, min(int(((ymin + ymax) / 2 / 1000) * screen_h), screen_h - 1))

        if step.action in (
            ActionType.CLICK, ActionType.TYPE, ActionType.CLEAR_AND_TYPE,
            ActionType.RIGHT_CLICK, ActionType.DOUBLE_CLICK,
        ):
            if target_x is None or target_y is None:
                return False, False, short_desc

            dom_handled = False
            if is_web_mode and orig_id is not None and not force_os_click:
                try:
                    if step.action == ActionType.CLICK:
                        resp = self.web_perser.click_element(orig_id)
                        dom_handled = resp.get("status") == "success"
                    elif step.action in (ActionType.TYPE, ActionType.CLEAR_AND_TYPE) and step.text_to_type is not None:
                        resp = self.web_perser.fill_element(
                            orig_id,
                            step.text_to_type,
                            clear=(step.action == ActionType.CLEAR_AND_TYPE),
                            submit=step.submit,
                        )
                        dom_handled = resp.get("status") == "success"
                except Exception:
                    dom_handled = False

            if dom_handled:
                return True, True, short_desc

            pyautogui.moveTo(target_x, target_y, duration=0.0)
            if step.action == ActionType.CLICK:
                pyautogui.click()
            elif step.action == ActionType.RIGHT_CLICK:
                pyautogui.rightClick()
            elif step.action == ActionType.DOUBLE_CLICK:
                pyautogui.doubleClick()
            elif step.action == ActionType.TYPE:
                pyautogui.click()
                time.sleep(0.03)
                _type_text(step.text_to_type or "")
                if step.submit:
                    pyautogui.press("enter")
            elif step.action == ActionType.CLEAR_AND_TYPE:
                pyautogui.click()
                time.sleep(0.03)
                pyautogui.hotkey("ctrl", "a")
                pyautogui.press("delete")
                _type_text(step.text_to_type or "")
                if step.submit:
                    pyautogui.press("enter")
            return True, False, short_desc

        if step.action == ActionType.PRESS_KEY and step.key:
            pyautogui.press(step.key.lower().strip())
            return True, False, short_desc
        if step.action == ActionType.HOT_KEY and step.hot_key:
            keys = [k.strip().lower() for k in step.hot_key.replace(",", "+").split("+")]
            pyautogui.hotkey(*keys)
            return True, False, short_desc
        if step.action == ActionType.SCROLL_UP:
            if is_web_mode:
                try:
                    self.web_perser.scroll("up", step.scroll_amount or 450)
                    return True, True, short_desc
                except Exception:
                    pass
            pyautogui.scroll(step.scroll_amount or 450)
            return True, False, short_desc
        if step.action == ActionType.SCROLL_DOWN:
            if is_web_mode:
                try:
                    self.web_perser.scroll("down", step.scroll_amount or 450)
                    return True, True, short_desc
                except Exception:
                    pass
            pyautogui.scroll(-(step.scroll_amount or 450))
            return True, False, short_desc
        if step.action == ActionType.OPEN_APP and step.app_or_web_name:
            prev_hwnd, prev_title = _get_foreground_hwnd_and_title()
            self.app_open(step.app_or_web_name)
            self._wait_for_window_or_tab(prev_hwnd, prev_title, target_hint=step.app_or_web_name)
            return True, False, short_desc
        if step.action == ActionType.OPEN_WEBSITE and step.app_or_web_name:
            prev_hwnd, prev_title = _get_foreground_hwnd_and_title()
            prev_url = self.web_perser.last_active_tab.get("url") or ""
            self.open_web(step.app_or_web_name, is_web_mode=is_web_mode)
            self._wait_for_window_or_tab(
                prev_hwnd, prev_title,
                target_hint="", is_web=is_web_mode, prev_url=prev_url,
            )
            return True, is_web_mode, short_desc
        if step.action == ActionType.WAIT:
            wait_s = step.wait_time if step.wait_time is not None else 0.8
            time.sleep(max(0.05, min(float(wait_s), 5.0)))
            return True, False, short_desc

        return False, False, short_desc

    def work_structured(self, goal: str, context_hints: str = "", max_turns: int = 20) -> WorkerReport:
        turn = 1
        consecutive_errors = 0
        final_status = "incomplete"
        final_summary = "Stopped before completion."
        session = WorkerSession(goal=goal, context_hints=context_hints)
        self._prev_turn_requested_shot = False
        force_next_shot = False
        had_error_or_abort = False

        use_vectors = os.getenv("LOCAL_MODEL", "false").lower() not in ("1", "true", "yes")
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
        last_web_url = ""

        session_tokens = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        session_dir = _PROJECT_ROOT / "debug_logs" / time.strftime("%Y%m%d_%H%M%S")
        session_dir.mkdir(parents=True, exist_ok=True)
        print(f"Saving turn screenshots to: {session_dir}")

        executor = ThreadPoolExecutor(max_workers=3)
        try:
            print(f"Goal: {goal}")
            while turn <= max_turns:
                print(f"\n------------------ Turn: {turn}/{max_turns} ------------------")
                t_turn_start = time.perf_counter()

                # ── PARALLEL LANE 1: Pre-LLM Observation (Scan + Conditional Screenshot + Memory) ──
                fg_hwnd, fg_title = _get_foreground_hwnd_and_title()
                is_chrome_active = "chrome" in fg_title.lower()
                if is_chrome_active and not self.web_perser.is_connected():
                    self.web_perser.wait_for_connection(timeout=2.0)

                want_web = is_chrome_active and self.web_perser.is_connected()
                # Decide early if we definitely need a screenshot so we can grab it in parallel with scan
                goal_low = goal.lower()
                likely_needs_shot = (
                    force_next_shot
                    or had_error_or_abort
                    or session._detect_cycle() is not None
                    or session.noop_count >= 1
                    or any(kw in goal_low for kw in _VISUAL_GOAL_KEYWORDS)
                )

                def _do_scan():
                    t0 = time.perf_counter()
                    if want_web:
                        self.web_perser.set_worker_status(True, f"Turn {turn}: Analyzing web page...")
                        include_tabs = (turn == 1) or (self.web_perser.last_active_tab.get("url") != last_web_url)
                        for attempt in range(2):
                            try:
                                els, _ = self.web_perser.scan_web(
                                    timeout=5.0 if attempt == 0 else 6.0,
                                    include_tabs=include_tabs,
                                )
                                if els:
                                    return True, els, self.web_perser.last_active_tab.get("url") or "", (time.perf_counter() - t0) * 1000
                                break
                            except Exception as scan_err:
                                print(f"[Bridge] scan_web attempt {attempt + 1} failed: {scan_err}")
                                if attempt == 0:
                                    time.sleep(0.5)
                        # Graceful fallback instead of crashing the whole task
                        els, _ = scan_desktop(max_depth=25, skip_chrome=False)
                        return False, els, self.web_perser.last_active_tab.get("url") or "", (time.perf_counter() - t0) * 1000
                    els, _ = scan_desktop(max_depth=25, skip_chrome=self.web_perser.is_connected())
                    return False, els, "", (time.perf_counter() - t0) * 1000

                def _do_shot():
                    t0 = time.perf_counter()
                    img = self._get_screenshot_for_llm()
                    return img, (time.perf_counter() - t0) * 1000

                def _do_mem():
                    nonlocal last_pb_key, cached_playbooks
                    pb_key = (fg_title or session.last_app, last_web_url)
                    if pb_key != last_pb_key:
                        cached_playbooks = match_playbooks(
                            app_title=fg_title or session.last_app,
                            url=last_web_url,
                            goal=goal,
                            max_chars=1100,
                        )
                        last_pb_key = pb_key
                    return get_worker_memory_pack(
                        goal=goal,
                        app_title=fg_title or session.last_app,
                        url=last_web_url,
                        extra_context=context_hints,
                        max_tokens=700,
                        use_vectors=use_vectors,
                        cached_notes=cached_notes,
                        cached_playbooks=cached_playbooks,
                    )

                fut_scan = executor.submit(_do_scan)
                fut_shot = executor.submit(_do_shot) if likely_needs_shot else None
                fut_mem = executor.submit(_do_mem)

                is_web_mode, raw_elements, current_url, scan_ms = fut_scan.result()
                memory_section = fut_mem.result()
                shot_ms = 0.0
                full_screenshot: Optional[Image.Image] = None
                if fut_shot is not None:
                    full_screenshot, shot_ms = fut_shot.result()

                # Re-sync playbooks only if URL changed after scan
                if current_url != last_web_url:
                    last_web_url = current_url
                    pb_key = (fg_title or session.last_app, current_url)
                    if pb_key != last_pb_key:
                        cached_playbooks = match_playbooks(
                            app_title=fg_title or session.last_app,
                            url=current_url,
                            goal=goal,
                            max_chars=1100,
                        )
                        last_pb_key = pb_key
                        memory_section = get_worker_memory_pack(
                            goal=goal,
                            app_title=fg_title or session.last_app,
                            url=current_url,
                            extra_context=context_hints,
                            max_tokens=700,
                            use_vectors=use_vectors,
                            cached_notes=cached_notes,
                            cached_playbooks=cached_playbooks,
                        )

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

                # ── STEP 3: Decide hybrid screenshot mode ──
                attach_shot, media_res = self._should_attach_screenshot(
                    goal=goal,
                    filtered=filtered,
                    session=session,
                    force_next_shot=force_next_shot,
                    had_error_or_abort=had_error_or_abort,
                )
                had_error_or_abort = False

                if attach_shot and full_screenshot is None:
                    t_s = time.perf_counter()
                    full_screenshot = self._get_screenshot_for_llm()
                    shot_ms += (time.perf_counter() - t_s) * 1000

                # ── STEP 4: Build prompt & call Gemini ──
                element_text = format_elements_for_prompt(
                    filtered, bg_windows, active_win, is_web_mode=is_web_mode
                )
                el_fingerprint = tuple((e["type"], e["name"][:24], (e.get("value") or "")[:24]) for e in filtered[:25])
                elements_sig = f"{active_win}|{current_url}|{hash(el_fingerprint)}"

                prompt_text = (
                    f"Goal: {goal}\n"
                    f"Turn: {turn}/{max_turns}\n"
                    f"Active URL: {current_url or 'N/A'}\n\n"
                    f"{memory_section}\n\n"
                    f"Session History:\n{session.format_history()}\n\n"
                    f"Elements:\n{element_text}\n\n"
                    f"Next action(s)?"
                )

                contents = [prompt_text]
                if attach_shot and full_screenshot is not None:
                    jpeg_bytes = _encode_jpeg_bytes(full_screenshot, quality=85)
                    contents.append(
                        types.Part.from_bytes(
                            data=jpeg_bytes,
                            mime_type="image/jpeg",
                            media_resolution=media_res,
                        )
                    )
                    sys_instr = SYSTEM_INSTRUCTION_VISION
                else:
                    sys_instr = SYSTEM_INSTRUCTION_TEXT

                t_llm = time.perf_counter()
                results = self.ai_client.models.generate_content(
                    model="gemini-3.1-flash-lite",
                    contents=contents,
                    config=types.GenerateContentConfig(
                        system_instruction=sys_instr,
                        response_mime_type="application/json",
                        response_schema=UIAction,
                        thinking_config=types.ThinkingConfig(thinking_budget=0),
                        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                        max_output_tokens=550,
                    ),
                )
                # --- A/B option: Gemini 3.5 Flash-Lite (uses thinking_level, NOT thinking_budget) ---
                # results = self.ai_client.models.generate_content(
                #     model="gemini-3.5-flash-lite",
                #     contents=contents,
                #     config=types.GenerateContentConfig(
                #         system_instruction=sys_instr,
                #         response_mime_type="application/json",
                #         response_schema=UIAction,
                #         thinking_config=types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL),
                #         max_output_tokens=550,
                #     ),
                # )
                llm_ms = (time.perf_counter() - t_llm) * 1000

                session_tokens["input_tokens"] += results.usage_metadata.prompt_token_count or 0
                session_tokens["output_tokens"] += results.usage_metadata.candidates_token_count or 0
                session_tokens["total_tokens"] += results.usage_metadata.total_token_count or 0

                try:
                    command = UIAction.model_validate_json(results.text)
                    if not command.actions:
                        raise ValueError("Model returned empty actions list.")
                    consecutive_errors = 0
                    self._prev_turn_requested_shot = force_next_shot
                    force_next_shot = bool(command.need_screenshot)
                    mode_tag = f"VISION:{media_res.name.split('_')[-1]}" if attach_shot and media_res else "TEXT"

                    def _fmt_step(s: StepAction) -> str:
                        lbl = s.action.value.upper()
                        if s.element_id is not None:
                            lbl += f"#{s.element_id}"
                        elif s.box_2d:
                            lbl += f"@{s.box_2d}"
                        if s.text_to_type:
                            lbl += f'"{s.text_to_type[:20]}"'
                        if s.submit:
                            lbl += "[enter]"
                        return lbl

                    actions_label = " -> ".join(_fmt_step(s) for s in command.actions)
                    print(f"[{mode_tag}] Executing ({len(command.actions)}): {actions_label} | {command.thought}")
                    if is_web_mode:
                        self.web_perser.set_worker_status(True, f"Turn {turn}: {actions_label}")
                except Exception as parse_error:
                    print(f"Parse error: {parse_error}\nRaw: {results.text[:200]}")
                    consecutive_errors += 1
                    had_error_or_abort = True
                    if consecutive_errors >= 3:
                        final_status, final_summary = "failed", "Repeated JSON parse errors."
                        break
                    turn += 1
                    continue

                # ── PARALLEL LANE 2: Queue debug screenshot off critical path ──
                first_step = command.actions[0]
                if full_screenshot is not None:
                    self._queue_debug_screenshot(
                        first_step, id_remap, raw_element_map, full_screenshot, turn, session_dir
                    )

                # ── Execution Router with Premoves & Runtime Abort Guards ──
                t_exec = time.perf_counter()
                pre_web_state = self.web_perser.get_page_state(timeout=0.2) if is_web_mode else None
                pre_hwnd, pre_title = _get_foreground_hwnd_and_title()
                pre_hash = _sample_screen_hash() if not is_web_mode else ""

                executed_descs: list[str] = []
                aborted_note = ""
                should_break_loop = False
                last_action_type = first_step.action
                batch_len = len(command.actions)

                # Bypass DOM click when a previous click appears to have had no effect (loop/noop)
                force_os_click = is_web_mode and (
                    session.noop_count >= 1 or session._detect_cycle() is not None
                )
                if force_os_click:
                    print("[Fallback] Bypassing DOM click -> forcing real OS click due to noop/cycle.")

                # Check if entire batch can run as a single Chrome EXECUTE_BATCH RPC
                dom_batch_eligible = (
                    is_web_mode
                    and not force_os_click
                    and batch_len >= 2
                    and all(
                        (
                            (s.action in (ActionType.CLICK, ActionType.TYPE, ActionType.CLEAR_AND_TYPE)
                             and s.element_id is not None and id_remap.get(s.element_id) is not None)
                            or s.action in (ActionType.SCROLL_UP, ActionType.SCROLL_DOWN)
                        )
                        for s in command.actions
                    )
                )

                batch_used = False
                if dom_batch_eligible:
                    js_steps = []
                    for s in command.actions:
                        if s.action == ActionType.CLICK:
                            js_steps.append({"op": "click", "element_id": id_remap[s.element_id]})
                        elif s.action in (ActionType.TYPE, ActionType.CLEAR_AND_TYPE):
                            js_steps.append({
                                "op": "fill",
                                "element_id": id_remap[s.element_id],
                                "text": s.text_to_type or "",
                                "clear": s.action == ActionType.CLEAR_AND_TYPE,
                                "submit": bool(s.submit),
                            })
                        elif s.action == ActionType.SCROLL_UP:
                            js_steps.append({"op": "scroll", "direction": "up", "amount": s.scroll_amount or 450})
                        elif s.action == ActionType.SCROLL_DOWN:
                            js_steps.append({"op": "scroll", "direction": "down", "amount": s.scroll_amount or 450})
                    try:
                        b_resp = self.web_perser.execute_batch(js_steps, timeout=5.0)
                        if b_resp.get("status") in ("success", "partial"):
                            batch_used = True
                            n_exec = int(b_resp.get("executed", 0))
                            for s in command.actions[:n_exec]:
                                executed_descs.append(s.action.value)
                                last_action_type = s.action
                            if b_resp.get("status") == "partial":
                                ab = b_resp.get("aborted_at", n_exec)
                                aborted_note = f"Executed {n_exec}/{batch_len} steps; aborted before step {ab + 1} due to DOM/URL change"
                                had_error_or_abort = True
                    except Exception:
                        batch_used = False

                if not batch_used:
                    start_url = current_url
                    for idx, step in enumerate(command.actions):
                        if step.action == ActionType.COMPLETE:
                            if self.web_perser.is_connected():
                                self.web_perser.set_worker_status(False)
                            final_status = (command.outcome or TaskOutcome.COMPLETED).value
                            final_summary = command.thought or "Completed."
                            executed_descs.append("complete")
                            should_break_loop = True
                            break

                        # Runtime abort guard before step i > 0 for cross-element actions
                        if idx > 0:
                            prev_step = command.actions[idx - 1]
                            is_same_target_or_kbd = (
                                step.action in (ActionType.PRESS_KEY, ActionType.HOT_KEY, ActionType.TYPE, ActionType.CLEAR_AND_TYPE)
                                and (step.element_id is None or step.element_id == prev_step.element_id)
                            )
                            if not is_same_target_or_kbd:
                                cur_hwnd, cur_title = _get_foreground_hwnd_and_title()
                                hwnd_shifted = cur_hwnd != pre_hwnd
                                url_shifted = False
                                if is_web_mode:
                                    st = self.web_perser.get_page_state(timeout=0.2)
                                    if st and st.get("url") and st.get("url") != start_url:
                                        url_shifted = True
                                if hwnd_shifted or url_shifted:
                                    reason = "URL change" if url_shifted else "window change"
                                    aborted_note = f"Executed {idx}/{batch_len} steps; aborted before step {idx + 1} due to {reason}"
                                    had_error_or_abort = True
                                    print(f"[Guard] {aborted_note}")
                                    break

                        ok, _, s_desc = self._execute_single_step(
                            step, is_web_mode, id_remap, raw_element_map, force_os_click=force_os_click
                        )
                        if not ok:
                            aborted_note = f"Executed {idx}/{batch_len} steps; failed on '{s_desc}'"
                            had_error_or_abort = True
                            consecutive_errors += 1
                            if consecutive_errors >= 3:
                                final_status, final_summary = "failed", "Repeated invalid targets."
                                should_break_loop = True
                            break
                        executed_descs.append(s_desc)
                        last_action_type = step.action

                exec_ms = (time.perf_counter() - t_exec) * 1000

                # Record turn into rolling WorkerSession
                short_desc = " -> ".join(executed_descs) if executed_descs else "noop"
                clean_thought = (command.thought or "").strip().replace("\n", " ")
                full_desc = f"{short_desc} | {aborted_note or clean_thought}"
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

                if should_break_loop:
                    print(f"[Timing] scan={scan_ms:.0f}ms shot={shot_ms:.0f}ms llm={llm_ms:.0f}ms exec={exec_ms:.0f}ms settle=0ms")
                    break

                # ── Adaptive Settle Polling ──
                t_settle = time.perf_counter()
                if last_action_type not in (ActionType.OPEN_APP, ActionType.OPEN_WEBSITE, ActionType.WAIT):
                    if is_web_mode:
                        expect_nav = any(s.submit for s in command.actions) or last_action_type == ActionType.CLICK
                        grace = 0.15 if expect_nav else 0.08
                        self._wait_for_settle_web(
                            pre_web_state,
                            grace_s=grace,
                            max_wait_s=2.5 if expect_nav else 0.9,
                            expect_nav=expect_nav,
                        )
                    else:
                        self._wait_for_settle_desktop(pre_hwnd, pre_title, pre_hash, grace_s=0.07, max_wait_s=0.85)
                settle_ms = (time.perf_counter() - t_settle) * 1000
                total_ms = (time.perf_counter() - t_turn_start) * 1000
                print(
                    f"[Timing] scan={scan_ms:.0f}ms shot={shot_ms:.0f}ms llm={llm_ms:.0f}ms "
                    f"exec={exec_ms:.0f}ms settle={settle_ms:.0f}ms | total={total_ms:.0f}ms"
                )

                turn += 1
            else:
                final_status = "failed"
                final_summary = f"Reached max_turns ({max_turns}) without completing."

        except KeyboardInterrupt:
            final_status, final_summary = "interrupted", "Interrupted by user."
        except Exception as e:
            final_status, final_summary = "failed", f"Error during computer task: {e}"
        finally:
            executor.shutdown(wait=False)
            if hasattr(self, "web_perser") and self.web_perser.is_connected():
                self.web_perser.set_worker_status(False)

            in_cost = session_tokens["input_tokens"] / 1_000_000 * 0.25
            out_cost = session_tokens["output_tokens"] / 1_000_000 * 1.50
            _bg_queue.put((
                "spending",
                _PROJECT_ROOT / "spending_data.json",
                json.dumps({
                    "goal": goal, "turns": turn, "status": final_status,
                    "input_tokens": session_tokens["input_tokens"],
                    "output_tokens": session_tokens["output_tokens"],
                    "total_session_cost": in_cost + out_cost,
                    "timestamp": time.time(),
                }),
            ))

            print("\n=== Session Summary ===")
            print(f"Status: {final_status} | Turns: {turn}")
            print(f"Total tokens: {session_tokens['input_tokens']} in / {session_tokens['output_tokens']} out")
            print(f"Estimated cost: ${in_cost + out_cost:.6f}")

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

    def _queue_debug_screenshot(
        self,
        step: StepAction,
        id_remap: dict,
        raw_element_map: dict,
        screenshot: Image.Image,
        turn: int,
        session_dir: Path,
    ) -> None:
        rect_to_draw = None
        if step.element_id is not None:
            orig_id = id_remap.get(step.element_id)
            if orig_id is not None and orig_id in raw_element_map:
                x1, y1, x2, y2 = raw_element_map[orig_id]["rect"]
                rect_to_draw = [x1, y1, x2, y2]
        elif step.box_2d and len(step.box_2d) == 4:
            ymin, xmin, ymax, xmax = step.box_2d
            rect_to_draw = [
                (xmin / 1000) * screenshot.width,
                (ymin / 1000) * screenshot.height,
                (xmax / 1000) * screenshot.width,
                (ymax / 1000) * screenshot.height,
            ]
        out_path = session_dir / f"turn_{turn:02d}_{step.action.value}.png"
        _bg_queue.put(("screenshot", screenshot, rect_to_draw, out_path))


if __name__ == "__main__":
    obj = computer_agent()
    print("Starting in 3sec please close the vscode window.")
    time.sleep(3)
    obj.work("open gmail then mail to ncdas293@gmail.com then write this subject: hey there here is ur purchase details , compose: your fish tank price is 980INR please collect it from the front desk thank you")
