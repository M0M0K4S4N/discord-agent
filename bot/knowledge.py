"""Knowledge base — a small SQLite + FTS5 store the agent can grow and search.

The trigram tokenizer matches substrings, so Thai text (written without spaces)
works as well as English; queries shorter than 3 chars fall back to LIKE.
Files dropped into the import dirs (*.md, *.txt) are upserted by path, so
re-importing after an edit updates instead of duplicating.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .text_files import replace_text

log = logging.getLogger("knowledge")

IMPORT_SUFFIXES = {".md", ".txt"}
_HEADING_RE = re.compile(r"^#{1,3}\s+(.+?)\s*$", re.MULTILINE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS docs_source ON docs(source) WHERE source <> '';
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    title, tags, content,
    content='docs', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
    INSERT INTO docs_fts(rowid, title, tags, content)
    VALUES (new.id, new.title, new.tags, new.content);
END;
CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, tags, content)
    VALUES ('delete', old.id, old.title, old.tags, old.content);
END;
CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON docs BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, tags, content)
    VALUES ('delete', old.id, old.title, old.tags, old.content);
    INSERT INTO docs_fts(rowid, title, tags, content)
    VALUES (new.id, new.title, new.tags, new.content);
END;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


class KnowledgeStore:
    """Docs table + FTS5 index; one instance per process, cheap sync calls."""

    def __init__(self, db_path: str | Path, max_doc_chars: int = 200_000,
                 import_dirs: list[str | Path] | None = None) -> None:
        self.db_path = Path(db_path)
        self.max_doc_chars = max_doc_chars
        self.import_dirs = [Path(p) for p in (import_dirs or [])]
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(_SCHEMA)
        columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(docs)")}
        if "category" not in columns:
            self.conn.execute("ALTER TABLE docs ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        if "curated" not in columns:
            self.conn.execute("ALTER TABLE docs ADD COLUMN curated INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()

    # ---------- writes ----------

    def save_managed(self, doc_id: int | None, title: str, content: str,
                     tags: str, category: str) -> dict:
        """Save a UI edit; imported content stays backed by its original file."""
        title, tags, category = title.strip(), tags.strip(), category.strip()
        if not title or not content.strip():
            raise ValueError("Title and content are required")
        if len(content) > self.max_doc_chars:
            raise ValueError(f"Content exceeds {self.max_doc_chars} characters")
        if len(title) > 200 or len(tags) > 500 or len(category) > 120:
            raise ValueError("Title, tags or category is too long")
        now = _now()
        with self.conn:
            if doc_id is None:
                cur = self.conn.execute(
                    "INSERT INTO docs (title, content, tags, category, curated, content_hash, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 1, ?, ?, ?)",
                    (title, content, tags, category, _hash(content.strip()), now, now))
                doc_id = cur.lastrowid
            else:
                old = self.get(doc_id)
                if old is None:
                    raise KeyError(doc_id)
                if old["content"] != content:
                    path = self._imported_path(old["source"])
                    if path is not None:
                        if path.read_text(encoding="utf-8", errors="replace").strip() != old["content"].strip():
                            raise ValueError("Source file changed or exceeds the import limit. Re-import before editing.")
                        replace_text(path, content)
                self.conn.execute(
                    "UPDATE docs SET title=?, content=?, tags=?, category=?, curated=1, content_hash=?, "
                    "updated_at=? WHERE id=?",
                    (title, content, tags, category, _hash(content.strip()), now, doc_id))
        assert doc_id is not None
        doc = self.get(doc_id)
        assert doc is not None
        return doc


    def add(self, title: str, content: str, source: str = "", tags: str = "") -> int:
        """Insert a doc, or update in place when `source` already exists. Returns id."""
        title = (title or "").strip() or "untitled"
        content = (content or "").strip()[: self.max_doc_chars]
        tags = (tags or "").strip()
        source = (source or "").strip()
        now = _now()
        h = _hash(content)
        if source:
            row = self.conn.execute("SELECT id FROM docs WHERE source = ?", (source,)).fetchone()
            if row:
                self.conn.execute(
                    "UPDATE docs SET title = ?, tags = ?, content = ?, content_hash = ?, "
                    "updated_at = ? WHERE id = ?",
                    (title, tags, content, h, now, row["id"]))
                self.conn.commit()
                return int(row["id"])
        cur = self.conn.execute(
            "INSERT INTO docs (title, source, tags, content, content_hash, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (title, source, tags, content, h, now, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def _imported_path(self, source: str) -> Path | None:
        """The file behind a doc, when it lives inside one of the import dirs."""
        if not source:
            return None
        try:
            p = Path(source).resolve()
        except OSError:
            return None
        for d in self.import_dirs:
            try:
                p.relative_to(Path(d).resolve())
            except (ValueError, OSError):
                continue
            return p if p.is_file() else None
        return None

    def delete(self, doc_id: int | str) -> bool:
        try:
            doc_id = int(doc_id)
        except (TypeError, ValueError):
            return False
        row = self.conn.execute("SELECT source FROM docs WHERE id = ?", (doc_id,)).fetchone()
        cur = self.conn.execute("DELETE FROM docs WHERE id = ?", (doc_id,))
        self.conn.commit()
        if cur.rowcount <= 0:
            return False
        path = self._imported_path(row["source"] if row else "")
        if path is not None:
            # otherwise the next /reload would import the doc straight back
            try:
                path.unlink()
                log.info("knowledge: removed %s with doc %d", path, doc_id)
            except OSError as e:
                log.warning("knowledge: deleted doc %d but could not remove %s: %s", doc_id, path, e)
        return True

    def import_dirs_now(self) -> tuple[int, int, int]:
        """Scan import dirs and upsert *.md/*.txt by path. Returns (added, updated, skipped)."""
        added = updated = skipped = 0
        for base in self.import_dirs:
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*")):
                if not path.is_file() or path.suffix.lower() not in IMPORT_SUFFIXES:
                    continue
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")[: self.max_doc_chars]
                except OSError as e:
                    log.warning("knowledge: cannot read %s: %s", path, e)
                    skipped += 1
                    continue
                source = str(path)
                h = _hash(text.strip())
                row = self.conn.execute(
                    "SELECT content_hash, title, tags, curated FROM docs WHERE source = ?", (source,)).fetchone()
                if row and row["content_hash"] == h:
                    skipped += 1
                    continue
                m = _HEADING_RE.search(text)
                title = m.group(1).strip() if m else path.stem
                if row and row["curated"]:
                    self.add(row["title"], text, source=source, tags=row["tags"])
                else:
                    self.add(title, text, source=source)
                if row:
                    updated += 1
                else:
                    added += 1
        if added or updated:
            log.info("knowledge: imported %d new, %d updated, %d unchanged",
                     added, updated, skipped)
        return added, updated, skipped

    # ---------- reads ----------

    def get(self, doc_id: int | str) -> dict | None:
        try:
            doc_id = int(doc_id)
        except (TypeError, ValueError):
            return None
        row = self.conn.execute("SELECT * FROM docs WHERE id = ?", (doc_id,)).fetchone()
        return dict(row) if row else None

    def list(self, limit: int = 20) -> list[dict]:
        rows = self.conn.execute(
            "SELECT id, title, source, tags, updated_at, length(content) AS chars "
            "FROM docs ORDER BY updated_at DESC, id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def search(self, query: str, limit: int = 5) -> list[dict]:
        """Top matches with a snippet; trigram match for >=3 chars else LIKE."""
        q = (query or "").strip()
        if not q:
            return []
        limit = max(1, int(limit))
        if len(q) >= 3:
            match = '"' + q.replace('"', '""') + '"'
            rows = self.conn.execute(
                "SELECT d.id, d.title, d.source, d.tags, "
                "snippet(docs_fts, 2, '[', ']', ' ... ', 24) AS snippet "
                "FROM docs_fts JOIN docs d ON d.id = docs_fts.rowid "
                "WHERE docs_fts MATCH ? ORDER BY rank LIMIT ?", (match, limit)).fetchall()
        else:
            like = f"%{q}%"
            rows = self.conn.execute(
                "SELECT id, title, source, tags, "
                "substr(content, 1, 160) AS snippet FROM docs "
                "WHERE title LIKE ? OR tags LIKE ? OR content LIKE ? "
                "ORDER BY updated_at DESC LIMIT ?", (like, like, like, limit)).fetchall()
        return [dict(r) for r in rows]

    def browse(self, query: str, category: str | None, limit: int, offset: int) -> dict:
        where = "WHERE (? IS NULL OR category = ?) AND " \
                "instr(lower(title || ' ' || tags || ' ' || content), lower(?)) > 0"
        params = (category, category, query.strip())
        rows = self.conn.execute(
            "SELECT id, title, source, tags, category, updated_at FROM docs " + where +
            " ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?", (*params, limit, offset))
        docs = [dict(row) for row in rows]
        total = self.conn.execute("SELECT count(*) FROM docs " + where, params).fetchone()[0]
        groups = self.conn.execute(
            "SELECT category, count(*) AS count FROM docs GROUP BY category ORDER BY category COLLATE NOCASE")
        return {"docs": docs, "total": total, "categories": [dict(row) for row in groups],
                "limit": limit, "max_doc_chars": self.max_doc_chars}

    def get_by_source(self, source: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM docs WHERE source = ?", (source,)).fetchone()
        return dict(row) if row else None

    def save_upload(self, filename: str, data: bytes, max_bytes: int) -> dict:
        """Write an uploaded file into the first import dir, then index it."""
        name = Path(filename or "").name  # strip any client-supplied path
        if not name or name.startswith("."):
            raise ValueError("invalid file name")
        if Path(name).suffix.lower() not in IMPORT_SUFFIXES:
            raise ValueError("only %s files are accepted" % ", ".join(sorted(IMPORT_SUFFIXES)))
        if not data:
            raise ValueError("file is empty")
        if len(data) > max_bytes:
            raise ValueError("file is larger than %d MB" % (max_bytes // (1024 * 1024)))
        if not self.import_dirs:
            raise ValueError("no import dir configured (knowledge.import_dirs)")
        base = self.import_dirs[0]
        base.mkdir(parents=True, exist_ok=True)
        target = base / name
        target.write_bytes(data)
        self.import_dirs_now()
        doc = self.get_by_source(str(target))
        if doc is None:
            raise ValueError("file was saved but could not be indexed")
        return doc

    def count(self) -> int:
        return int(self.conn.execute("SELECT count(*) FROM docs").fetchone()[0])

    def close(self) -> None:
        self.conn.close()
