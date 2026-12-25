from datetime import datetime
from pathlib import Path
import re
import shutil
from typing import Optional
from urllib.parse import urlparse
import uuid

from .storage import (
    PENDING_DIR,
    PLAYBOOKS_DIR,
    RUNS_DIR,
    VAULT_DIR,
    _db_lock,
    _get_conn,
    format_frontmatter,
    hybrid_search,
    index_run_episode,
    parse_frontmatter,
    upsert_single_file,
)

MEMORY_MD = VAULT_DIR / "MEMORY.md"
INDEX_MD = VAULT_DIR / "INDEX.md"

_CORE_WORKER_SECTIONS = ("UI Preferences", "Paths & Defaults", "Accounts & Aliases")


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-") or "item"


def _normalize_line(line: str) -> str:
    no_comment = re.sub(r"<!--.*?-->", "", line)
    return re.sub(r"\s+", " ", no_comment.strip().lstrip("-*•").strip()).lower()


def _extract_bullets(text: str) -> list[str]:
    bullets: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("<!--"):
            continue
        if s.startswith(("-", "*")):
            s = s.lstrip("-*").strip()
        if s:
            bullets.append(s)
    return bullets


def _trim_at_line_boundary(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    lines = text.splitlines()
    kept: list[str] = []
    used = 0
    for ln in lines:
        extra = len(ln) + (1 if kept else 0)
        if used + extra > max_chars:
            break
        kept.append(ln)
        used += extra
    return "\n".join(kept).rstrip()


# ─── Core Profile (MEMORY.md — shared by Anna & Worker) ─────────────────────

def get_core_key_slots() -> set[str]:
    if not MEMORY_MD.exists():
        return set()
    raw = MEMORY_MD.read_text(encoding="utf-8")
    return {m.lower() for m in re.findall(r"<!--\s*key:([^>\s]+)\s*-->", raw)}


def _strip_prompt_noise(text: str) -> str:
    text = re.sub(r"\s*<!--.*?-->", "", text)
    text = re.sub(r"^#\s+Core Memory\s*\n+", "", text, flags=re.IGNORECASE)
    return text.strip()


def get_core_memory(section: Optional[str] = None, max_chars: int = 2000) -> str:
    if not MEMORY_MD.exists():
        return ""
    text = MEMORY_MD.read_text(encoding="utf-8").lstrip("\ufeff").strip()
    if section:
        m = re.search(
            rf"^##\s+{re.escape(section)}\s*\n(.*?)(?=^##\s|\Z)",
            text,
            flags=re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        text = m.group(1).strip() if m else ""
    text = _strip_prompt_noise(text)
    return _trim_at_line_boundary(text, max_chars)


def get_core_memory_sections(sections: tuple[str, ...] = _CORE_WORKER_SECTIONS, max_chars: int = 1600) -> str:
    blocks: list[str] = []
    used = 0
    for sec in sections:
        content = get_core_memory(sec, max_chars=700)
        if not content:
            continue
        block = f"## {sec}\n{content}"
        if used + len(block) > max_chars:
            break
        blocks.append(block)
        used += len(block)
    return "\n\n".join(blocks)


def update_core_memory_section(section: str, entry: str, key_slot: str = "") -> Path:
    """Atomically add/update a bullet inside MEMORY.md (tagged with key_slot so updates replace cleanly)."""
    MEMORY_MD.parent.mkdir(parents=True, exist_ok=True)
    if MEMORY_MD.exists():
        shutil.copy2(MEMORY_MD, MEMORY_MD.with_suffix(".md.bak"))
        text = MEMORY_MD.read_text(encoding="utf-8").lstrip("\ufeff")
    else:
        text = "# Core Memory\n"

    clean_entry = entry.strip().lstrip("-*").strip()
    marker_tag = f" <!-- key:{key_slot.strip().lower()} -->" if key_slot and key_slot.strip() else ""
    bullet = f"- {clean_entry}{marker_tag}"
    key_needle = f"<!-- key:{key_slot.strip().lower()} -->" if key_slot and key_slot.strip() else ""
    title_prefix = clean_entry.split(":", 1)[0].strip().lower() + ":" if ":" in clean_entry else ""

    pattern = re.compile(
        rf"(^##\s+{re.escape(section)}\s*\n)(.*?)(?=^##\s|\Z)",
        flags=re.MULTILINE | re.DOTALL | re.IGNORECASE,
    )
    match = pattern.search(text)
    if match:
        header, body = match.group(1), match.group(2)
        lines = [ln for ln in body.splitlines() if ln.strip()]
        replaced = False
        new_norm = _normalize_line(clean_entry)
        for i, ln in enumerate(lines):
            ln_low = ln.lower()
            ln_norm = _normalize_line(ln)
            if (
                ln_norm == new_norm
                or (key_needle and key_needle in ln_low)
                or (title_prefix and ln_norm.startswith(title_prefix))
            ):
                lines[i] = bullet
                replaced = True
                break
        if not replaced:
            lines.append(bullet)
        new_section = header + "\n".join(lines) + "\n\n"
        updated_text = text[: match.start()] + new_section + text[match.end() :]
    else:
        sep = "\n\n" if text.strip() else ""
        updated_text = f"{text.rstrip()}{sep}## {section}\n{bullet}\n"

    tmp_path = MEMORY_MD.with_suffix(".md.tmp")
    tmp_path.write_text(updated_text.rstrip() + "\n", encoding="utf-8")
    tmp_path.replace(MEMORY_MD)
    return MEMORY_MD


def remove_core_memory_entry(title: str, key_slot: str = "") -> bool:
    """Remove a forgotten entry from MEMORY.md so Anna & worker stop obeying it."""
    if not MEMORY_MD.exists():
        return False
    text = MEMORY_MD.read_text(encoding="utf-8").lstrip("\ufeff")
    key_needle = f"<!-- key:{key_slot.strip().lower()} -->" if key_slot and key_slot.strip() else ""
    title_prefix = f"{title.strip().lower()}:" if title and title.strip() else ""

    lines = text.splitlines()
    new_lines: list[str] = []
    removed = False
    for ln in lines:
        ln_low = ln.lower()
        ln_norm = _normalize_line(ln)
        if ln.lstrip().startswith("-") and (
            (key_needle and key_needle in ln_low)
            or (title_prefix and ln_norm.startswith(title_prefix))
        ):
            removed = True
            continue
        new_lines.append(ln)

    if removed:
        shutil.copy2(MEMORY_MD, MEMORY_MD.with_suffix(".md.bak"))
        tmp_path = MEMORY_MD.with_suffix(".md.tmp")
        tmp_path.write_text("\n".join(new_lines).rstrip() + "\n", encoding="utf-8")
        tmp_path.replace(MEMORY_MD)
    return removed


# ─── Playbooks (curated procedural memory with safe merge & word boundaries) ─

def _keyword_matches(term: str, domain: str, app_title: str, goal: str) -> int:
    tl = term.lower().strip()
    if not tl:
        return 0
    if domain and tl == domain:
        return 10  # Exact domain match wins
    if domain and "." in tl and tl in domain:
        return 7
    word_pat = re.compile(rf"(?<![a-z0-9]){re.escape(tl)}(?![a-z0-9])", flags=re.IGNORECASE)
    if app_title and word_pat.search(app_title):
        return 5
    if goal and word_pat.search(goal):
        return 3
    return 0


def match_playbooks(
    app_title: str = "",
    url: str = "",
    goal: str = "",
    max_playbooks: int = 2,
    max_chars: int = 1800,
) -> str:
    """Return only verified playbooks matching the active URL domain, window, or goal."""
    domain = urlparse(url).netloc.lower().removeprefix("www.") if url else ""
    if not any((domain, app_title, goal)):
        return ""

    scored: list[tuple[int, str, str]] = []
    for path in sorted(PLAYBOOKS_DIR.glob("*.md")):
        meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
        if not meta.get("verified", False) or not body:
            continue
        terms = meta.get("match") or [meta.get("app_key", path.stem)]
        if isinstance(terms, str):
            terms = [terms]

        score = sum(_keyword_matches(t, domain, app_title, goal) for t in terms)
        if score > 0:
            scored.append((score, str(meta.get("app_key", path.stem)), body))

    scored.sort(key=lambda item: item[0], reverse=True)
    chunks, used = [], 0
    for _, key, body in scored[:max_playbooks]:
        block = f"[{key}]\n{body}"
        if used + len(block) > max_chars:
            break
        chunks.append(block)
        used += len(block)
    return "\n\n".join(chunks)


def list_playbooks_summary() -> str:
    """Compact index injected into Anna so she knows which verified playbooks exist."""
    items = []
    for path in sorted(PLAYBOOKS_DIR.glob("*.md")):
        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        if meta.get("verified", False):
            items.append(str(meta.get("app_key", path.stem)))
    return ", ".join(items) if items else "None"


def _existing_bullets_for_app(app_key: str) -> set[str]:
    """Collect normalized bullets across verified and pending playbooks using exact app_key match."""
    seen: set[str] = set()
    slug = _slugify(app_key)
    for folder in (PLAYBOOKS_DIR, PENDING_DIR):
        for path in folder.glob("*.md"):
            meta, body = parse_frontmatter(path.read_text(encoding="utf-8"))
            key = _slugify(str(meta.get("app_key", path.stem)))
            if key == slug:
                for b in _extract_bullets(body):
                    seen.add(_normalize_line(b))
    return seen


def save_playbook(
    app_key: str,
    instructions: str,
    match_terms: Optional[list[str]] = None,
    verified: bool = True,
    replace: bool = False,
    embed: bool = True,
) -> Optional[Path]:
    """Safely append/merge rules into playbooks/; deduplicate drafts in playbooks_pending/."""
    new_bullets = _extract_bullets(instructions)
    if not new_bullets:
        return None

    if not verified:
        existing = _existing_bullets_for_app(app_key)
        novel = [b for b in new_bullets if _normalize_line(b) not in existing]
        if not novel:
            return None
        terms = match_terms or [app_key]
        filename = f"{datetime.now().strftime('%Y%m%d_%H%M%S')}_{_slugify(app_key)}.md"
        path = PENDING_DIR / filename
        meta = {
            "app_key": app_key,
            "match": terms,
            "verified": False,
            "updated": datetime.now().strftime("%Y-%m-%d"),
        }
        comments = "\n".join(
            ln for ln in instructions.splitlines() if ln.strip().startswith("<!--")
        )
        body = (comments + "\n\n" if comments else "") + "\n".join(f"- {b}" for b in novel)
        path.write_text(f"{format_frontmatter(meta)}\n\n{body}\n", encoding="utf-8")
        return path

    # Verified playbook: preserve existing frontmatter & merge rules unless replace=True
    path = PLAYBOOKS_DIR / f"{_slugify(app_key)}.md"
    existing_meta: dict = {}
    existing_bullets: list[str] = []
    if path.exists() and not replace:
        shutil.copy2(path, path.with_suffix(".md.bak"))
        existing_meta, existing_body = parse_frontmatter(path.read_text(encoding="utf-8"))
        existing_bullets = _extract_bullets(existing_body)

    merged_terms: list[str] = []
    seen_terms: set[str] = set()
    raw_terms = [
        *(existing_meta.get("match") if isinstance(existing_meta.get("match"), list) else []),
        *(match_terms or [app_key]),
    ]
    for t in raw_terms:
        clean = str(t).strip()
        if clean and clean.lower() not in seen_terms:
            seen_terms.add(clean.lower())
            merged_terms.append(clean)

    seen_norm = {_normalize_line(b) for b in existing_bullets}
    merged_bullets = list(existing_bullets)
    for b in new_bullets:
        norm = _normalize_line(b)
        if norm not in seen_norm:
            seen_norm.add(norm)
            merged_bullets.append(b)

    meta = dict(existing_meta)
    meta.update({
        "app_key": existing_meta.get("app_key", app_key),
        "match": merged_terms or [app_key],
        "verified": True,
        "updated": datetime.now().strftime("%Y-%m-%d"),
    })
    body = "\n".join(f"- {b}" for b in merged_bullets)
    path.write_text(f"{format_frontmatter(meta)}\n\n{body}\n", encoding="utf-8")
    try:
        upsert_single_file(path, col_name="knowledge", default_cat="playbook", embed=embed)
    except Exception:
        pass
    return path


def review_pending_playbook(action: str, filename: str = "", embed: bool = True) -> str:
    """List, approve (merge into verified playbooks/), or dismiss staged quirk drafts."""
    act = action.lower().strip()
    pending = sorted(PENDING_DIR.glob("*.md"))

    if act == "list":
        if not pending:
            return "No pending playbook drafts."
        items = []
        for p in pending:
            meta, body = parse_frontmatter(p.read_text(encoding="utf-8"))
            first = (_extract_bullets(body) or [body[:80]])[0]
            items.append(f"- {p.name} ({meta.get('app_key', p.stem)}): {first}")
        return "Pending playbook drafts:\n" + "\n".join(items)

    if not filename:
        return "Provide 'filename' from playbook_review(action='list')."
    target = PENDING_DIR / Path(filename).name
    if not target.exists():
        return f"Pending draft '{filename}' not found."

    if act == "approve":
        meta, body = parse_frontmatter(target.read_text(encoding="utf-8"))
        app_key = str(meta.get("app_key") or target.stem)
        match_terms = meta.get("match") if isinstance(meta.get("match"), list) else [app_key]
        merged_path = save_playbook(
            app_key=app_key,
            instructions=body,
            match_terms=match_terms,
            verified=True,
            embed=embed,
        )
        target.unlink()
        return f"Approved and merged '{filename}' into {merged_path.name if merged_path else app_key}."

    if act == "dismiss":
        target.unlink()
        return f"Dismissed pending draft '{filename}'."

    return f"Unknown playbook_review action '{action}'. Use 'list', 'approve', or 'dismiss'."


# ─── Unified Worker Memory Packer (Anna <-> Worker Bridge) ───────────────────

def get_worker_memory_pack(
    goal: str,
    app_title: str = "",
    url: str = "",
    extra_context: str = "",
    max_tokens: int = 700,
    use_vectors: bool = True,
    cached_notes: Optional[str] = None,
    cached_playbooks: Optional[str] = None,
) -> str:
    """Assemble a compact, scoped memory pack for computer_worker within a char/token budget."""
    char_budget = max_tokens * 4
    blocks: list[str] = []
    used = 0

    def _add(label: str, text: str) -> None:
        nonlocal used
        clean = text.strip()
        if not clean:
            return
        block = f"{label}:\n{clean}"
        if used + len(block) > char_budget:
            remaining = char_budget - used - len(label) - 4
            if remaining > 80:
                block = f"{label}:\n{clean[:remaining].rstrip()}…"
                blocks.append(block)
                used = char_budget
            return
        blocks.append(block)
        used += len(block)

    core_worker = get_core_memory_sections(_CORE_WORKER_SECTIONS, max_chars=900)
    _add("Core Preferences & Defaults", core_worker)

    if extra_context and extra_context.strip():
        _add("Task Context from Anna", extra_context)

    playbooks_text = (
        cached_playbooks
        if cached_playbooks is not None
        else match_playbooks(app_title=app_title, url=url, goal=goal, max_chars=1100)
    )
    _add("Relevant App Playbooks", playbooks_text)

    if cached_notes is not None:
        _add("Relevant Vault Notes", cached_notes)
    else:
        include_eps = any(w in goal.lower() for w in ("retry", "again", "last time", "previous", "failed"))
        try:
            hits = hybrid_search(
                query=f"{goal} {app_title}".strip(),
                ktop=3,
                include_episodes=include_eps,
                scope="worker",
                use_vectors=use_vectors,
                min_score=0.015,
            )
            if hits:
                lines = [f"- {h.format_compact(max_chars=200)}" for h in hits]
                _add("Relevant Vault Notes", "\n".join(lines))
        except Exception:
            pass

    return "\n\n".join(blocks) if blocks else "None"


# ─── Episodic Run Logs (separate 'episodes' collection) ──────────────────────

def record_worker_run(
    goal: str,
    status: str,
    summary: str,
    steps: int,
    final_app: str = "",
    final_url: str = "",
    key_actions: Optional[list[str]] = None,
    learned_quirks: Optional[list[str]] = None,
    embed: bool = True,
) -> Path:
    ts = datetime.now()
    ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
    slug = _slugify(goal[:40])
    run_id = f"run-{ts.strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:6]}"
    run_path = RUNS_DIR / f"{ts.strftime('%Y%m%d_%H%M%S')}_{slug}.md"

    quirks = [q.strip() for q in (learned_quirks or []) if q and q.strip()]
    actions_md = "\n".join(f"- {a}" for a in (key_actions or [])) or "- None"
    quirks_md = "\n".join(f"- {q}" for q in quirks) if quirks else "None"

    meta = {
        "id": run_id,
        "date": ts_str,
        "status": status,
        "steps": steps,
        "final_app": final_app,
        "final_url": final_url,
    }
    content = (
        f"{format_frontmatter(meta)}\n\n"
        f"# Run: {goal}\n\n"
        f"**Summary:** {summary}\n\n"
        f"**Learned quirks:**\n{quirks_md}\n\n"
        f"## Key Actions\n{actions_md}\n"
    )
    run_path.write_text(content, encoding="utf-8")

    domain = urlparse(final_url).netloc.lower().removeprefix("www.") if final_url else ""
    app_key = domain or final_app or ""
    links = [x for x in (domain, final_app[:30]) if x]
    mem_text = (
        f"On {ts.strftime('%Y-%m-%d %H:%M')}, computer task '{goal}' ended with "
        f"status='{status}' after {steps} steps (app='{final_app or 'unknown'}', "
        f"url='{final_url or 'n/a'}'). Summary: {summary}"
    )
    index_run_episode(
        run_id=run_id,
        run_path=run_path,
        title=f"Computer run: {goal[:50]}",
        summary_text=mem_text,
        status=status,
        app_key=app_key,
        links=links,
        date_str=ts_str,
        embed=embed,
    )

    if quirks:
        target_app = domain or final_app or "general"
        for q in quirks:
            save_playbook(
                app_key=target_app,
                instructions=(
                    f"<!-- Candidate from run on {ts.strftime('%Y-%m-%d %H:%M')} -->\n"
                    f"<!-- Task: {goal} | Outcome: {status} -->\n\n"
                    f"- {q}"
                ),
                match_terms=[target_app],
                verified=False,
            )

    return run_path


# ─── Auto-generated Map of Content (vault/INDEX.md with real Obsidian paths) ─

def generate_index_md() -> Path:
    """Regenerate vault/INDEX.md using path-aliased wikilinks that resolve in Obsidian."""
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT title, category, date, path FROM notes "
                "WHERE status='active' AND collection_name='knowledge' "
                "ORDER BY category, date DESC"
            ).fetchall()
        finally:
            conn.close()

    by_cat: dict[str, list] = {}
    for r in rows:
        by_cat.setdefault(r["category"], []).append(r)

    lines = [
        "# Vault Index (Map of Content)",
        f"_Updated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}_",
        "",
        "## Core",
        "- [[MEMORY|Core Memory]] — Identity, accounts, paths & UI preferences",
        "",
    ]
    for cat in sorted(by_cat):
        lines.append(f"## {cat.title()}")
        for r in by_cat[cat][:40]:
            # Convert "vault/notes/2026..._foo.md" -> "notes/2026..._foo" for real Obsidian resolution
            rel = r["path"].replace("\\", "/")
            if rel.startswith("vault/"):
                rel = rel[len("vault/"):]
            if rel.endswith(".md"):
                rel = rel[:-3]
            lines.append(f"- [[{rel}|{r['title']}]] ({r['date'][:10]})")
        lines.append("")

    pending = sorted(PENDING_DIR.glob("*.md"))
    if pending:
        lines.append("## Pending Playbook Drafts")
        for p in pending:
            lines.append(f"- [[playbooks_pending/{p.stem}|{p.name}]]")
        lines.append("")

    INDEX_MD.write_text("\n".join(lines), encoding="utf-8")
    return INDEX_MD
