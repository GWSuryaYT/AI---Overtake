from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
from typing import Optional
import uuid

import chromadb
from dotenv import load_dotenv
from google import genai
from google.genai import types

from .chunker import Chunky

load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")

_EMBED_MODEL = "gemini-embedding-2"
_EMBED_DIM = 768
_WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")

_STOPWORDS = {
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "to", "of", "in", "on", "at", "by", "for", "with", "about", "as", "into",
    "from", "up", "out", "over", "after", "and", "or", "but", "if", "so",
    "do", "did", "does", "done", "have", "has", "had", "my", "me", "i",
    "you", "your", "he", "him", "his", "she", "her", "it", "its", "we", "our",
    "they", "them", "this", "that", "these", "those", "am", "can", "could",
    "will", "would", "shall", "should", "may", "might", "hey", "buddy", "please",
    "lets", "let", "work", "just", "now", "like", "very", "also", "some", "any",
    "one", "thing", "open", "opening", "web", "page", "pages",
    "find", "search", "look", "show", "give", "tell", "go",
    "want", "need", "help", "make", "what", "how", "when", "where", "who", "why", "which",
}

MAX_VEC_DIST_STRICT = 0.38

# Resolve paths relative to project root (backend/llm_agent/storage.py -> parents[2])
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
VAULT_DIR = _PROJECT_ROOT / "vault"
NOTES_DIR = VAULT_DIR / "notes"
PLAYBOOKS_DIR = VAULT_DIR / "playbooks"
PENDING_DIR = VAULT_DIR / "playbooks_pending"
RUNS_DIR = VAULT_DIR / "runs"
ARCHIVE_DIR = VAULT_DIR / "archive"
INDEX_DB_PATH = _PROJECT_ROOT / "context-storage" / "vault.db"

for _d in (NOTES_DIR, PLAYBOOKS_DIR, PENDING_DIR, RUNS_DIR, ARCHIVE_DIR, INDEX_DB_PATH.parent):
    _d.mkdir(parents=True, exist_ok=True)

_ai_client: Optional[genai.Client] = None


def _get_genai_client() -> Optional[genai.Client]:
    global _ai_client
    key = os.getenv("GEMINI_KEY")
    if not key:
        return None
    if _ai_client is None:
        _ai_client = genai.Client(api_key=key)
    return _ai_client


chunk = Chunky()

# ─── ChromaDB (safe get-or-create with cosine metric) ───────────────────────
chroma = chromadb.PersistentClient(str(_PROJECT_ROOT / "context-storage"))


def _get_or_create_cosine_collection(name: str):
    try:
        return chroma.get_collection(name)
    except Exception:
        return chroma.create_collection(name, metadata={"hnsw:space": "cosine"})


knowledge_collection = _get_or_create_cosine_collection("knowledge")
episodes_collection = _get_or_create_cosine_collection("episodes")

# ─── SQLite FTS5 + Wikilink Graph + Sync State ──────────────────────────────
_db_lock = threading.Lock()


def _get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(str(INDEX_DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    return conn


def _init_db() -> None:
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS notes (
                    note_id TEXT PRIMARY KEY,
                    path TEXT UNIQUE NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    key_slot TEXT DEFAULT '',
                    scope TEXT DEFAULT 'anna,worker',
                    status TEXT DEFAULT 'active',
                    superseded_by TEXT DEFAULT '',
                    source TEXT DEFAULT 'user_explicit',
                    confidence REAL DEFAULT 1.0,
                    tags TEXT DEFAULT '',
                    links TEXT DEFAULT '',
                    body TEXT NOT NULL,
                    collection_name TEXT NOT NULL,
                    date TEXT NOT NULL,
                    valid_from TEXT DEFAULT '',
                    sha256 TEXT NOT NULL,
                    mtime REAL NOT NULL,
                    last_accessed TEXT DEFAULT '',
                    retrieval_count INTEGER DEFAULT 0,
                    embedded INTEGER DEFAULT 0,
                    embed_model TEXT DEFAULT '',
                    embed_dim INTEGER DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS wikilinks (
                    src_id TEXT NOT NULL,
                    target TEXT NOT NULL,
                    PRIMARY KEY (src_id, target)
                );

                CREATE TABLE IF NOT EXISTS tombstones (
                    key_or_title TEXT PRIMARY KEY,
                    deleted_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                    note_id UNINDEXED,
                    title,
                    category,
                    tags,
                    links,
                    body,
                    tokenize = 'porter unicode61'
                );
                """
            )
            # Safe schema migration for pre-existing vault.db
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(notes)").fetchall()
            }
            if "embedded" not in existing_cols:
                conn.execute("ALTER TABLE notes ADD COLUMN embedded INTEGER DEFAULT 0;")
            if "embed_model" not in existing_cols:
                conn.execute("ALTER TABLE notes ADD COLUMN embed_model TEXT DEFAULT '';")
            if "embed_dim" not in existing_cols:
                conn.execute("ALTER TABLE notes ADD COLUMN embed_dim INTEGER DEFAULT 0;")
            conn.commit()
        finally:
            conn.close()


_init_db()


# ─── Helpers ────────────────────────────────────────────────────────────────

@dataclass
class SearchResult:
    note_id: str
    title: str
    category: str
    body: str
    date: str
    path: str
    status: str
    score: float
    collection: str = "knowledge"
    links: list[str] = field(default_factory=list)
    linked_summaries: list[str] = field(default_factory=list)
    key_slot: str = ""
    scope: str = "anna,worker"
    distance: Optional[float] = None

    def format_compact(self, max_chars: int = 380) -> str:
        snippet = self.body.strip().replace("\n", " ")
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1].rstrip() + "…"
        date_tag = self.date[:10] if self.date else "undated"
        header = f"[{self.category} | {self.title} | {date_tag}]"
        out = f"{header} {snippet}"
        if self.linked_summaries:
            out += f" (Linked: {'; '.join(self.linked_summaries[:2])})"
        return out


def _slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-") or "note"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_frontmatter(text: str) -> tuple[dict, str]:
    """Robust YAML frontmatter parser (UTF-8 BOM, quotes, colons, JSON lists)."""
    clean = text.lstrip("\ufeff")
    if not clean.startswith("---"):
        return {}, clean.strip()
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?(.*)$", clean, flags=re.DOTALL)
    if not m:
        return {}, clean.strip()

    raw_meta, body = m.group(1), m.group(2).strip()
    meta: dict = {}
    current_list_key: Optional[str] = None

    for line in raw_meta.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        list_item = re.match(r"^\s*-\s+(.*)$", line)
        if list_item and current_list_key:
            val = list_item.group(1).strip().strip("'\"")
            if isinstance(meta.get(current_list_key), list):
                meta[current_list_key].append(val)
            else:
                meta[current_list_key] = [val]
            continue

        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        current_list_key = None

        if v == "":
            meta[k] = []
            current_list_key = k
        elif v.startswith("[") and v.endswith("]"):
            try:
                parsed = json.loads(v)
                meta[k] = parsed if isinstance(parsed, list) else [str(parsed)]
            except Exception:
                inner = v[1:-1].strip()
                meta[k] = (
                    [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
                    if inner
                    else []
                )
        elif v.lower() in ("true", "false"):
            meta[k] = v.lower() == "true"
        elif v.startswith('"') and v.endswith('"'):
            try:
                meta[k] = json.loads(v)
            except Exception:
                meta[k] = v[1:-1]
        elif v.startswith("'") and v.endswith("'"):
            meta[k] = v[1:-1].replace("''", "'")
        else:
            try:
                meta[k] = float(v) if "." in v else int(v)
            except ValueError:
                meta[k] = v
    return meta, body


def format_frontmatter(meta: dict) -> str:
    """Safely serialize frontmatter dictionary to YAML (JSON-quoting strings & lists)."""
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, bool):
            lines.append(f"{k}: {'true' if v else 'false'}")
        elif isinstance(v, (int, float)):
            lines.append(f"{k}: {v}")
        elif isinstance(v, list):
            items = ", ".join(json.dumps(str(x), ensure_ascii=False) for x in v)
            lines.append(f"{k}: [{items}]")
        else:
            lines.append(f"{k}: {json.dumps(str(v), ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def _extract_wikilinks(text: str, explicit_links: Optional[list[str]] = None) -> list[str]:
    found = [m.split("|", 1)[0].strip() for m in _WIKILINK_RE.findall(text)]
    merged: list[str] = []
    seen: set[str] = set()
    for item in [*(explicit_links or []), *found]:
        clean = item.strip()
        low = clean.lower()
        if clean and low not in seen:
            seen.add(low)
            merged.append(clean)
    return merged


def _build_embed_text(title: str, category: str, tags: list[str], links: list[str], body: str) -> str:
    """Official gemini-embedding-2 asymmetric document format: title: {title} | text: {content}."""
    safe_title = title.strip() if title and title.strip() else "none"
    content_parts = [body.strip()]
    meta_tail = []
    if category:
        meta_tail.append(f"Category: {category}")
    if tags:
        meta_tail.append(f"Tags: {', '.join(tags)}")
    if links:
        meta_tail.append(f"Links: {', '.join(links)}")
    if meta_tail:
        content_parts.append(" | ".join(meta_tail))
    return f"title: {safe_title} | text: {' '.join(content_parts)}"


def gemini_encodding(text: str, is_query: bool = False) -> Optional[list[float]]:
    """Compute a 768-dim L2-normalized gemini-embedding-2 vector."""
    client = _get_genai_client()
    if client is None:
        return None
    payload = f"task: search result | query: {text}" if is_query else text
    try:
        response = client.models.embed_content(
            model=_EMBED_MODEL,
            contents=payload,
            config=types.EmbedContentConfig(output_dimensionality=_EMBED_DIM),
        )
        return response.embeddings[0].values
    except Exception as e:
        print(f"[Storage] Embedding error: {e}")
        return None


def _get_collection(name: str):
    return episodes_collection if name == "episodes" else knowledge_collection


def _normalize_scope(scope: Optional[list[str] | str]) -> list[str]:
    if not scope:
        return ["anna", "worker"]
    if isinstance(scope, str):
        return [s.strip().lower() for s in scope.split(",") if s.strip()]
    return [str(s).strip().lower() for s in scope if str(s).strip()]


def _upsert_index_row(
    note_id: str,
    rel_path: str,
    title: str,
    category: str,
    key_slot: str,
    scope: list[str],
    status: str,
    superseded_by: str,
    source: str,
    confidence: float,
    tags: list[str],
    links: list[str],
    body: str,
    collection_name: str,
    date_str: str,
    valid_from: str,
    sha256: str,
    mtime: float,
    embed: bool = True,
) -> None:
    tags_str = ", ".join(tags)
    links_str = ", ".join(links)
    scope_str = ",".join(scope)

    did_embed = 0
    used_model = ""
    used_dim = 0
    col = _get_collection(collection_name)

    if status != "active":
        try:
            col.delete(ids=[note_id])
        except Exception:
            pass
    elif embed:
        embed_text = _build_embed_text(title, category, tags, links, body)
        vec = gemini_encodding(embed_text, is_query=False)
        if vec is not None:
            col.upsert(
                ids=[note_id],
                documents=[body],
                embeddings=[vec],
                metadatas=[{
                    "title": title,
                    "category": category,
                    "key_slot": key_slot,
                    "scope": scope_str,
                    "status": status,
                    "source": source,
                    "date": date_str,
                    "path": rel_path,
                    "links": links_str,
                }],
            )
            did_embed = 1
            used_model = _EMBED_MODEL
            used_dim = _EMBED_DIM

    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                """
                INSERT INTO notes (
                    note_id, path, title, category, key_slot, scope, status,
                    superseded_by, source, confidence, tags, links, body,
                    collection_name, date, valid_from, sha256, mtime,
                    embedded, embed_model, embed_dim
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(note_id) DO UPDATE SET
                    path=excluded.path,
                    title=excluded.title,
                    category=excluded.category,
                    key_slot=excluded.key_slot,
                    scope=excluded.scope,
                    status=excluded.status,
                    superseded_by=excluded.superseded_by,
                    source=excluded.source,
                    confidence=excluded.confidence,
                    tags=excluded.tags,
                    links=excluded.links,
                    body=excluded.body,
                    collection_name=excluded.collection_name,
                    date=excluded.date,
                    valid_from=excluded.valid_from,
                    sha256=excluded.sha256,
                    mtime=excluded.mtime,
                    embedded=excluded.embedded,
                    embed_model=excluded.embed_model,
                    embed_dim=excluded.embed_dim
                """,
                (
                    note_id, rel_path, title, category, key_slot, scope_str, status,
                    superseded_by, source, confidence, tags_str, links_str, body,
                    collection_name, date_str, valid_from, sha256, mtime,
                    did_embed, used_model, used_dim,
                ),
            )
            conn.execute("DELETE FROM notes_fts WHERE note_id = ?", (note_id,))
            if status == "active":
                conn.execute(
                    "INSERT INTO notes_fts (note_id, title, category, tags, links, body) VALUES (?, ?, ?, ?, ?, ?)",
                    (note_id, title, category, tags_str, links_str, body),
                )
            conn.execute("DELETE FROM wikilinks WHERE src_id = ?", (note_id,))
            for lnk in links:
                conn.execute(
                    "INSERT OR IGNORE INTO wikilinks (src_id, target) VALUES (?, ?)",
                    (note_id, lnk.lower()),
                )
            conn.commit()
        finally:
            conn.close()


def _delete_index_row(note_id: str, collection_name: str = "knowledge") -> None:
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute("DELETE FROM notes WHERE note_id = ?", (note_id,))
            conn.execute("DELETE FROM notes_fts WHERE note_id = ?", (note_id,))
            conn.execute("DELETE FROM wikilinks WHERE src_id = ?", (note_id,))
            conn.commit()
        finally:
            conn.close()
    for col in (knowledge_collection, episodes_collection):
        try:
            col.delete(ids=[note_id])
        except Exception:
            pass


# ─── Public Write / Supersede / Forget API ──────────────────────────────────

def is_tombstoned(title_or_key: str) -> bool:
    if not title_or_key or not title_or_key.strip():
        return False
    needle = title_or_key.strip().lower()
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                "SELECT 1 FROM tombstones WHERE key_or_title = ?", (needle,)
            ).fetchone()
        finally:
            conn.close()
    return row is not None


def supersede_by_key(key_slot: str, new_note_id: str, incoming_source: str = "user_explicit") -> list[str]:
    """Mark older active notes sharing the same canonical key_slot as superseded and archive them."""
    if not key_slot:
        return []
    superseded_ids: list[str] = []
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                "SELECT note_id, path, source, title FROM notes WHERE key_slot = ? AND status = 'active' AND note_id != ?",
                (key_slot, new_note_id),
            ).fetchall()
        finally:
            conn.close()

    for row in rows:
        if row["source"] == "user_explicit" and incoming_source != "user_explicit":
            continue
        old_path = _PROJECT_ROOT / row["path"]
        if old_path.exists():
            raw = old_path.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(raw)
            meta["status"] = "superseded"
            meta["superseded_by"] = new_note_id
            archive_path = ARCHIVE_DIR / old_path.name
            archive_path.write_text(format_frontmatter(meta) + "\n\n" + body + "\n", encoding="utf-8")
            old_path.unlink()
            rel_archive = str(archive_path.relative_to(_PROJECT_ROOT))
        else:
            rel_archive = row["path"]

        with _db_lock:
            conn = _get_conn()
            try:
                conn.execute(
                    "UPDATE notes SET status='superseded', superseded_by=?, path=?, embedded=0 WHERE note_id=?",
                    (new_note_id, rel_archive, row["note_id"]),
                )
                conn.execute("DELETE FROM notes_fts WHERE note_id = ?", (row["note_id"],))
                conn.commit()
            finally:
                conn.close()
        try:
            knowledge_collection.delete(ids=[row["note_id"]])
        except Exception:
            pass
        superseded_ids.append(row["note_id"])
    return superseded_ids


def store_memory(
    text: str,
    title: str = "Memory",
    category: str = "preference",
    links: Optional[list[str]] = None,
    key_slot: str = "",
    scope: Optional[list[str] | str] = None,
    source: str = "user_explicit",
    confidence: float = 1.0,
    tags: Optional[list[str]] = None,
    collection_name: str = "knowledge",
    extra_meta: Optional[dict] = None,
    subdir: Optional[str] = None,
    embed: bool = True,
) -> Optional[Path]:
    """Write a structured Markdown note to vault/ and index into SQLite FTS5 + Chroma."""
    clean_title = title.strip() or "Memory"
    if source != "user_explicit" and (is_tombstoned(clean_title) or (key_slot and is_tombstoned(key_slot))):
        return None

    ts = datetime.now()
    date_str = ts.strftime("%Y-%m-%d %H:%M:%S")
    clean_text = text.strip()
    clean_tags = [t.strip() for t in (tags or []) if t and t.strip()]
    clean_links = _extract_wikilinks(clean_text, links)
    clean_scope = _normalize_scope(scope)
    note_id = f"{_slugify(clean_title[:36])}-{uuid.uuid4().hex[:8]}"

    target_dir = NOTES_DIR / subdir if subdir else NOTES_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    # Include note_id suffix to prevent same-second filename collisions
    note_path = target_dir / f"{ts.strftime('%Y%m%d_%H%M%S')}_{_slugify(clean_title[:40])}_{note_id[-6:]}.md"

    # Authority check before overwriting existing key_slot
    if key_slot and source != "user_explicit":
        with _db_lock:
            conn = _get_conn()
            try:
                existing = conn.execute(
                    "SELECT source FROM notes WHERE key_slot = ? AND status = 'active' LIMIT 1",
                    (key_slot,),
                ).fetchone()
            finally:
                conn.close()
        if existing and existing["source"] == "user_explicit":
            key_slot = ""

    meta = {
        "id": note_id,
        "title": clean_title,
        "category": category,
        "key": key_slot,
        "scope": clean_scope,
        "status": "active",
        "superseded_by": "",
        "source": source,
        "confidence": confidence,
        "tags": clean_tags,
        "links": clean_links,
        "date": date_str,
        "valid_from": ts.strftime("%Y-%m-%d"),
    }
    if extra_meta:
        meta.update(extra_meta)

    links_md = (
        "\n\nRelated: " + " ".join(f"[[{lnk}]]" for lnk in clean_links)
        if clean_links
        else ""
    )
    full_content = f"{format_frontmatter(meta)}\n\n# {clean_title}\n\n{clean_text}{links_md}\n"
    note_path.write_text(full_content, encoding="utf-8")

    rel_path = str(note_path.relative_to(_PROJECT_ROOT))
    _upsert_index_row(
        note_id=note_id,
        rel_path=rel_path,
        title=clean_title,
        category=category,
        key_slot=key_slot,
        scope=clean_scope,
        status="active",
        superseded_by="",
        source=source,
        confidence=confidence,
        tags=clean_tags,
        links=clean_links,
        body=clean_text,
        collection_name=collection_name,
        date_str=date_str,
        valid_from=ts.strftime("%Y-%m-%d"),
        sha256=_sha256_text(full_content),
        mtime=note_path.stat().st_mtime,
        embed=embed,
    )

    if key_slot and collection_name == "knowledge":
        supersede_by_key(key_slot, note_id, incoming_source=source)

    return note_path


def index_run_episode(
    run_id: str,
    run_path: Path,
    title: str,
    summary_text: str,
    status: str,
    app_key: str = "",
    links: Optional[list[str]] = None,
    date_str: str = "",
    embed: bool = True,
) -> None:
    """Index a worker run log strictly inside the 'episodes' collection (accessible to retry lookups)."""
    ts_str = date_str or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rel_path = str(run_path.relative_to(_PROJECT_ROOT))
    raw = run_path.read_text(encoding="utf-8") if run_path.exists() else summary_text
    _upsert_index_row(
        note_id=run_id,
        rel_path=rel_path,
        title=title,
        category=f"episode:{status}",
        key_slot=f"run.{_slugify(app_key)}" if app_key else "",
        scope=["anna", "worker"],
        status="active",
        superseded_by="",
        source="worker_inferred",
        confidence=1.0 if status == "completed" else 0.6,
        tags=["run", status, app_key] if app_key else ["run", status],
        links=_extract_wikilinks(summary_text, links),
        body=summary_text,
        collection_name="episodes",
        date_str=ts_str,
        valid_from=ts_str[:10],
        sha256=_sha256_text(raw),
        mtime=run_path.stat().st_mtime if run_path.exists() else datetime.now().timestamp(),
        embed=embed,
    )


def find_active_note(note_id_or_title: str) -> Optional[sqlite3.Row]:
    """Find an active note with exact ID/title priority before substring match."""
    needle = note_id_or_title.strip().lower()
    if not needle:
        return None
    with _db_lock:
        conn = _get_conn()
        try:
            row = conn.execute(
                """
                SELECT * FROM notes
                WHERE status = 'active' AND (
                    lower(note_id) = ? OR lower(title) = ? OR lower(title) LIKE ?
                )
                ORDER BY
                    CASE
                        WHEN lower(note_id) = ? THEN 0
                        WHEN lower(title) = ? THEN 1
                        ELSE 2
                    END,
                    date DESC
                LIMIT 1
                """,
                (needle, needle, f"%{needle}%", needle, needle),
            ).fetchone()
        finally:
            conn.close()
    return row


def forget_note(note_id_or_title: str) -> tuple[bool, str, Optional[dict]]:
    """Delete an active note from disk + index + vectors and record a tombstone."""
    row = find_active_note(note_id_or_title)
    if not row:
        return False, f"No active note matched '{note_id_or_title}'.", None

    info = {
        "note_id": row["note_id"],
        "title": row["title"],
        "key_slot": row["key_slot"] or "",
        "path": row["path"],
    }

    path = _PROJECT_ROOT / row["path"]
    if path.exists():
        path.unlink()

    _delete_index_row(row["note_id"], row["collection_name"])
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with _db_lock:
        conn = _get_conn()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO tombstones (key_or_title, deleted_at) VALUES (?, ?)",
                (row["title"].lower(), now_str),
            )
            if row["key_slot"]:
                conn.execute(
                    "INSERT OR REPLACE INTO tombstones (key_or_title, deleted_at) VALUES (?, ?)",
                    (row["key_slot"].lower(), now_str),
                )
            conn.commit()
        finally:
            conn.close()
    return True, f"Forgot note '{row['title']}' ({row['note_id']}).", info


def read_note(note_id_or_title: str) -> Optional[dict]:
    """Read a full active Markdown note and its 1-hop forward/backlinks."""
    row = find_active_note(note_id_or_title)
    if not row:
        return None
    with _db_lock:
        conn = _get_conn()
        try:
            forward = [
                r["target"]
                for r in conn.execute(
                    "SELECT target FROM wikilinks WHERE src_id = ?", (row["note_id"],)
                ).fetchall()
            ]
            backlinks = [
                r["title"]
                for r in conn.execute(
                    "SELECT n.title FROM wikilinks w JOIN notes n ON n.note_id = w.src_id "
                    "WHERE n.status='active' AND (w.target = ? OR w.target = ?)",
                    (row["title"].lower(), row["note_id"].lower()),
                ).fetchall()
            ]
        finally:
            conn.close()

    full_path = _PROJECT_ROOT / row["path"]
    raw_content = full_path.read_text(encoding="utf-8") if full_path.exists() else row["body"]
    return {
        "note_id": row["note_id"],
        "title": row["title"],
        "category": row["category"],
        "date": row["date"],
        "status": row["status"],
        "path": row["path"],
        "links": forward,
        "backlinks": backlinks,
        "content": raw_content,
    }


# ─── Obsidian <-> Index Incremental Sync (including single-file upsert) ──────

def upsert_single_file(path: Path, col_name: str = "knowledge", default_cat: str = "playbook", embed: bool = True) -> bool:
    """Incrementally index a single Markdown file without rescanning the whole vault."""
    if not path.exists():
        return False
    rel_path = str(path.relative_to(_PROJECT_ROOT))
    raw = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)

    # Skip unverified playbooks inside playbooks/
    if col_name == "knowledge" and default_cat == "playbook" and not meta.get("verified", False):
        return False

    sha = _sha256_text(raw)
    title = str(meta.get("title") or meta.get("app_key") or path.stem)
    if is_tombstoned(title):
        return False

    note_id = str(meta.get("id") or f"{_slugify(path.stem)}-{sha[:8]}")
    category = str(meta.get("category") or default_cat)
    if col_name == "episodes" and meta.get("status"):
        category = f"episode:{meta['status']}"
    status = "active" if col_name == "episodes" else str(meta.get("status") or "active")
    tags = meta.get("tags") or meta.get("match") or []
    if isinstance(tags, str):
        tags = [tags]
    links = _extract_wikilinks(body, meta.get("links") if isinstance(meta.get("links"), list) else None)
    date_str = str(
        meta.get("date")
        or meta.get("updated")
        or datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    )
    _upsert_index_row(
        note_id=note_id,
        rel_path=rel_path,
        title=title,
        category=category,
        key_slot=str(meta.get("key") or ""),
        scope=_normalize_scope(meta.get("scope")),
        status=status,
        superseded_by=str(meta.get("superseded_by") or ""),
        source=str(meta.get("source") or "user_explicit"),
        confidence=float(meta.get("confidence", 1.0)),
        tags=[str(t) for t in tags],
        links=links,
        body=body,
        collection_name=col_name,
        date_str=date_str,
        valid_from=str(meta.get("valid_from") or date_str[:10]),
        sha256=sha,
        mtime=path.stat().st_mtime,
        embed=embed,
    )
    return True


def sync_vault(embed: bool = True) -> dict:
    """Incrementally sync vault files; re-embeds any active row where embedded=0 or model/dim changed."""
    stats = {"added_or_updated": 0, "deleted": 0, "unchanged": 0, "skipped_unverified": 0}
    seen_paths: set[str] = set()

    with _db_lock:
        conn = _get_conn()
        try:
            existing_rows = {
                r["path"]: (
                    r["note_id"],
                    r["sha256"],
                    r["collection_name"],
                    r["embedded"] or 0,
                    r["embed_model"] or "",
                    r["embed_dim"] or 0,
                )
                for r in conn.execute(
                    "SELECT path, note_id, sha256, collection_name, embedded, embed_model, embed_dim FROM notes"
                ).fetchall()
            }
        finally:
            conn.close()

    scan_targets = [
        (NOTES_DIR, "knowledge", "preference"),
        (PLAYBOOKS_DIR, "knowledge", "playbook"),
        (RUNS_DIR, "episodes", "episode"),
    ]
    for folder, col_name, default_cat in scan_targets:
        if not folder.exists():
            continue
        for path in folder.rglob("*.md"):
            rel_path = str(path.relative_to(_PROJECT_ROOT))
            seen_paths.add(rel_path)
            raw = path.read_text(encoding="utf-8")
            sha = _sha256_text(raw)
            prev = existing_rows.get(rel_path)

            needs_embed = False
            if prev:
                _, prev_sha, _, prev_emb, prev_model, prev_dim = prev
                if embed and (prev_emb == 0 or prev_model != _EMBED_MODEL or prev_dim != _EMBED_DIM):
                    needs_embed = True
                if prev_sha == sha and not needs_embed:
                    stats["unchanged"] += 1
                    continue

            ok = upsert_single_file(path, col_name=col_name, default_cat=default_cat, embed=embed)
            if ok:
                stats["added_or_updated"] += 1
            else:
                stats["skipped_unverified"] += 1

    # Remove deleted files from index (ignore archive/ entries)
    for rel_path, (note_id, _, col_name, _, _, _) in existing_rows.items():
        if rel_path.startswith("vault" + os.sep + "archive") or rel_path.startswith("vault/archive"):
            continue
        if rel_path not in seen_paths and not (_PROJECT_ROOT / rel_path).exists():
            _delete_index_row(note_id, col_name)
            stats["deleted"] += 1

    return stats


# ─── Hybrid Retrieval (Stopword-safe FTS5 + Cosine Vector + RRF k=60) ─────────

def _extract_query_tokens(query: str) -> list[str]:
    raw_tokens = re.findall(r"[\w@.-]+", query, flags=re.UNICODE)
    out: list[str] = []
    seen: set[str] = set()
    for t in raw_tokens:
        clean = t.strip("._-")
        low = clean.lower()
        if len(clean) < 2 or low in _STOPWORDS or low in seen:
            continue
        seen.add(low)
        out.append(clean)
    return out[:12]


def _fts_search(conn: sqlite3.Connection, query: str, limit: int) -> tuple[list[sqlite3.Row], set[str], list[str]]:
    tokens = _extract_query_tokens(query)
    if not tokens:
        return [], set(), []
    # Try AND first for high precision, fall back to OR if too sparse
    if len(tokens) > 1:
        and_expr = " AND ".join(f'"{t}"' for t in tokens[:6])
        try:
            rows = conn.execute(
                "SELECT note_id, bm25(notes_fts) AS rank FROM notes_fts WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",
                (and_expr, limit),
            ).fetchall()
            if len(rows) >= 2:
                return rows, {r["note_id"] for r in rows}, tokens
            and_ids = {r["note_id"] for r in rows}
        except Exception:
            and_ids = set()
    else:
        and_ids = set()
    or_expr = " OR ".join(f'"{t}"' for t in tokens)
    try:
        rows = conn.execute(
            "SELECT note_id, bm25(notes_fts) AS rank FROM notes_fts WHERE notes_fts MATCH ? ORDER BY rank LIMIT ?",
            (or_expr, limit),
        ).fetchall()
        return rows, and_ids, tokens
    except Exception:
        return [], and_ids, tokens


def _recency_score(date_str: str) -> float:
    try:
        dt = datetime.strptime(date_str[:10], "%Y-%m-%d")
        age_days = max(0.0, (datetime.now() - dt).days)
        return 1.0 / (1.0 + age_days / 45.0)
    except Exception:
        return 0.5


def hybrid_search(
    query: str,
    ktop: int = 5,
    include_episodes: bool = False,
    category: Optional[str] = None,
    scope: Optional[str] = None,
    use_vectors: bool = True,
    min_score: float = 0.015,
    expand_links: bool = True,
) -> list[SearchResult]:
    """Reciprocal Rank Fusion (k=60) combining stopword-filtered FTS5 BM25 + cosine Chroma vectors."""
    if not query or not query.strip():
        return []

    if category and category.lower().startswith("episode"):
        include_episodes = True

    k_rrf = 60.0
    candidate_scores: dict[str, float] = {}
    vec_distances: dict[str, float] = {}

    # 1. FTS5 BM25 leg (top 10 so weak tail doesn't defeat scoring)
    with _db_lock:
        conn = _get_conn()
        try:
            fts_rows, fts_and_ids, query_tokens = _fts_search(conn, query, limit=min(10, ktop * 2))
        finally:
            conn.close()
    fts_ids = {row["note_id"] for row in fts_rows}
    for rank, row in enumerate(fts_rows, start=1):
        candidate_scores[row["note_id"]] = candidate_scores.get(row["note_id"], 0.0) + 1.0 / (k_rrf + rank)

    # 2. Vector cosine leg (strict distance <= 0.60)
    if use_vectors:
        q_vec = gemini_encodding(query, is_query=True)
        if q_vec is not None:
            cols = [knowledge_collection]
            if include_episodes:
                cols.append(episodes_collection)
            for col in cols:
                count = col.count()
                if count == 0:
                    continue
                res = col.query(
                    query_embeddings=[q_vec],
                    n_results=min(ktop * 3, count),
                    where={"status": "active"},
                    include=["distances"],
                )
                ids = res["ids"][0] if res and res.get("ids") else []
                dists = res["distances"][0] if res and res.get("distances") else []
                for rank, (nid, dist) in enumerate(zip(ids, dists), start=1):
                    if dist is not None and dist <= 0.60:
                        vec_distances[nid] = dist
                        candidate_scores[nid] = candidate_scores.get(nid, 0.0) + 1.0 / (k_rrf + rank)

    if not candidate_scores:
        return []

    # 3. Hydrate rows + exact scope filtering + recency/access/distance scoring
    placeholders = ",".join("?" for _ in candidate_scores)
    with _db_lock:
        conn = _get_conn()
        try:
            rows = conn.execute(
                f"SELECT * FROM notes WHERE note_id IN ({placeholders}) AND status = 'active'",
                tuple(candidate_scores.keys()),
            ).fetchall()
        finally:
            conn.close()

    results: list[SearchResult] = []
    for row in rows:
        if not include_episodes and row["collection_name"] == "episodes":
            continue
        if category and not row["category"].lower().startswith(category.lower()):
            continue
        row_scopes = {s.strip().lower() for s in (row["scope"] or "").split(",") if s.strip()}
        if scope and scope.lower() not in row_scopes:
            continue

        rrf = candidate_scores.get(row["note_id"], 0.0)
        in_fts = row["note_id"] in fts_ids
        in_vec = row["note_id"] in vec_distances
        dist = vec_distances.get(row["note_id"])

        # Keep only: dual-leg agreement, strong vector hit, or exact/single-token FTS match
        strong_vec = in_vec and dist is not None and dist <= MAX_VEC_DIST_STRICT
        strong_fts = in_fts and (len(query_tokens) == 1 or row["note_id"] in fts_and_ids)
        print(f"[RAG] {row['title']} | fts={in_fts} and={row['note_id'] in fts_and_ids} dist={dist}")
        if not ((in_fts and in_vec) or strong_vec or strong_fts):
            continue

        rec = _recency_score(row["date"])
        access_boost = min(1.0, (row["retrieval_count"] or 0) / 10.0)
        final_score = rrf * (0.7 + 0.2 * rec + 0.1 * access_boost)
        links = [x.strip() for x in (row["links"] or "").split(",") if x.strip()]

        results.append(
            SearchResult(
                note_id=row["note_id"],
                title=row["title"],
                category=row["category"],
                body=row["body"],
                date=row["date"],
                path=row["path"],
                status=row["status"],
                score=final_score,
                collection=row["collection_name"],
                links=links,
                key_slot=row["key_slot"] or "",
                scope=row["scope"] or "anna,worker",
                distance=dist,
            )
        )

    results.sort(key=lambda r: r.score, reverse=True)
    results = results[:ktop]

    # 4. 1-hop [[wikilink]] expansion (matches title, note_id, or filename stem)
    if expand_links and results:
        with _db_lock:
            conn = _get_conn()
            try:
                for item in results[:3]:
                    if not item.links:
                        continue
                    summaries: list[str] = []
                    for target in item.links[:3]:
                        t_low = target.split("|", 1)[0].strip().lower()
                        t_stem = Path(t_low).stem
                        linked = conn.execute(
                            """
                            SELECT title, body FROM notes
                            WHERE status = 'active' AND (
                                lower(title) = ? OR lower(note_id) = ? OR lower(path) LIKE ?
                            ) LIMIT 1
                            """,
                            (t_low, t_low, f"%{t_stem}.md"),
                        ).fetchone()
                        if linked:
                            short = linked["body"].replace("\n", " ")[:90].strip()
                            summaries.append(f"[[{linked['title']}]] {short}")
                    item.linked_summaries = summaries

                now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                for item in results:
                    conn.execute(
                        "UPDATE notes SET last_accessed=?, retrieval_count=retrieval_count+1 WHERE note_id=?",
                        (now_str, item.note_id),
                    )
                conn.commit()
            finally:
                conn.close()

    return results


def search_memory(
    query: str,
    ktop: int = 5,
    include_episodes: bool = True,
    use_vectors: bool = True,
) -> list[str]:
    """Formatted hybrid search results (includes title, category, date, and 1-hop links)."""
    return [
        r.format_compact()
        for r in hybrid_search(
            query,
            ktop=ktop,
            include_episodes=include_episodes,
            use_vectors=use_vectors,
        )
    ]


# ─── Legacy wrappers kept for backwards compatibility ───────────────────────

def store(para: str, chunk_size: int = 250, overlap: int = 40):
    chunks = chunk.chunk_maker(paragraph=para, overlap=overlap, chunk_size=chunk_size)
    for idx, text in enumerate(chunks, start=1):
        store_memory(text=text, title=f"Note chunk {idx}", category="note")
    print("Successfully stored it in the database. Thank You.")


def result(user_request: str, ktop: int = 2) -> list[str]:
    return search_memory(user_request, ktop=ktop)
