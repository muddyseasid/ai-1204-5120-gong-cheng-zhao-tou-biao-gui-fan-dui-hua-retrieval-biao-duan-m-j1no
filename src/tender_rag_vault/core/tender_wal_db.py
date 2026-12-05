"""SQLite WAL 状态存储、事务控制与原子 JSON 落盘组件。"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_POLICY: dict[str, Any] = {
    "policy_version": "2026.04.r1",
    "retrieval": {
        "bm25_k1": 1.45,
        "bm25_b": 0.72,
        "rrf_k": 60,
        "bm25_weight": 0.52,
        "semantic_weight": 0.48,
        "vector_dim": 64,
        "default_top_k": 5,
        "min_fused_score": 0.005,
    },
    "security": {
        "levels": {
            "PUBLIC": 0,
            "BIDDER_ONLY": 1,
            "CONFIDENTIAL_FLOOR": 2,
            "SECRET_RESERVE": 3,
        },
        "strict_lot_isolation": True,
        "fail_closed_on_unknown_level": True,
    },
    "timeline": {
        "allow_future_addendum_citations": False,
        "require_exact_offset_match": True,
        "max_supersession_hops": 16,
        "reject_on_coexistence_overlap": True,
        "coexistence_grouping_keys": ["lot_code", "boq_code", "security_level"],
    },
    "answer": {
        "max_citations_per_sheet": 4,
        "min_excerpt_chars": 8,
        "refuse_when_empty_evidence": True,
    },
}

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS tender_clauses (
        clause_id TEXT PRIMARY KEY,
        lot_code TEXT NOT NULL,
        security_level TEXT NOT NULL,
        boq_code TEXT NOT NULL,
        chapter_ref TEXT NOT NULL,
        revision_no INTEGER NOT NULL DEFAULT 1,
        effective_from TEXT NOT NULL,
        effective_until TEXT,
        superseded_by TEXT,
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        raw_text TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS addendum_revisions (
        addendum_id TEXT PRIMARY KEY,
        project_code TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        edition_no INTEGER NOT NULL,
        parent_edition_no INTEGER NOT NULL,
        effective_from TEXT NOT NULL,
        bid_opening_deadline TEXT NOT NULL,
        supersedes_json TEXT NOT NULL,
        replacements_json TEXT NOT NULL,
        origin_map_json TEXT NOT NULL DEFAULT '{}',
        merged_revoked_json TEXT NOT NULL DEFAULT '[]',
        overlap_resolution_mode TEXT NOT NULL DEFAULT 'REJECT_BATCH',
        notes TEXT NOT NULL,
        published_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS lot_acl_grants (
        grant_id TEXT PRIMARY KEY,
        principal_id TEXT NOT NULL UNIQUE,
        role_name TEXT NOT NULL,
        allowed_lots_json TEXT NOT NULL,
        max_security_level TEXT NOT NULL,
        acl_edition_no INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vault_state_meta (
        state_key TEXT PRIMARY KEY,
        edition_no INTEGER NOT NULL,
        acl_edition_no INTEGER NOT NULL,
        policy_hash TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS qa_audit_records (
        audit_id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        principal_id TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        bid_opening_time TEXT NOT NULL,
        addendum_edition INTEGER NOT NULL,
        acl_edition INTEGER NOT NULL,
        policy_hash TEXT NOT NULL,
        query_text TEXT NOT NULL,
        resolved_query TEXT NOT NULL,
        verdict TEXT NOT NULL,
        cited_clause_ids_json TEXT NOT NULL,
        leaked_count INTEGER NOT NULL DEFAULT 0,
        expired_count INTEGER NOT NULL DEFAULT 0,
        offset_mismatch_count INTEGER NOT NULL DEFAULT 0,
        coexistence_conflict_count INTEGER NOT NULL DEFAULT 0,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_clauses_lot ON tender_clauses(lot_code, status)",
    "CREATE INDEX IF NOT EXISTS idx_audit_lot ON qa_audit_records(lot_code, addendum_edition)",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_utc_iso(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_policy_config(path: str | Path | None = None) -> dict[str, Any]:
    merged = copy.deepcopy(DEFAULT_POLICY)
    if path is None:
        return merged
    cfg_path = Path(path)
    if not cfg_path.is_file():
        return merged
    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    if isinstance(loaded, dict):
        for key, value in loaded.items():
            if isinstance(value, dict) and isinstance(merged.get(key), dict):
                merged[key].update(value)
            else:
                merged[key] = value
    return merged


def compute_config_hash(
    policy: dict[str, Any],
    edition_no: int,
    acl_edition_no: int,
    corpus_digest: str = "",
) -> str:
    canonical = json.dumps(
        {
            "policy": policy,
            "edition_no": int(edition_no),
            "acl_edition_no": int(acl_edition_no),
            "corpus_digest": corpus_digest,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def atomic_write_json(target_path: str | Path, payload: Any) -> Path:
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".tmp", dir=str(dest.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise
    return dest


class TenderWalDatabase:
    """面向招投标版本链与台账的 SQLite WAL 数据库封装。"""

    def __init__(self, db_path: str | Path, policy: dict[str, Any] | None = None) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initial_policy = copy.deepcopy(policy or DEFAULT_POLICY)
        self._initialize_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self.write_transaction() as conn:
            for stmt in SCHEMA_STATEMENTS:
                conn.execute(stmt)
            self._migrate_addendum_columns(conn)
            self._migrate_audit_columns(conn)
            row = conn.execute(
                "SELECT state_key FROM vault_state_meta WHERE state_key = 'global'"
            ).fetchone()
            if row is None:
                now = utc_now_iso()
                initial_hash = compute_config_hash(self.initial_policy, 1, 1, "")
                conn.execute(
                    """
                    INSERT INTO vault_state_meta (
                        state_key, edition_no, acl_edition_no, policy_hash, policy_json, updated_at
                    ) VALUES ('global', 1, 1, ?, ?, ?)
                    """,
                    (
                        initial_hash,
                        json.dumps(self.initial_policy, ensure_ascii=False, sort_keys=True),
                        now,
                    ),
                )

    @staticmethod
    def _migrate_addendum_columns(conn: sqlite3.Connection) -> None:
        """为早期数据库补登补遗来源链与重叠裁决列，保证旧库平滑升级。"""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(addendum_revisions)").fetchall()}
        defaults = {
            "origin_map_json": "TEXT NOT NULL DEFAULT '{}'",
            "merged_revoked_json": "TEXT NOT NULL DEFAULT '[]'",
            "overlap_resolution_mode": "TEXT NOT NULL DEFAULT 'REJECT_BATCH'",
        }
        for column, ddl in defaults.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE addendum_revisions ADD COLUMN {column} {ddl}")

    @staticmethod
    def _migrate_audit_columns(conn: sqlite3.Connection) -> None:
        """为早期审计表补登并存冲突计数列。"""
        existing = {row["name"] for row in conn.execute("PRAGMA table_info(qa_audit_records)").fetchall()}
        if "coexistence_conflict_count" not in existing:
            conn.execute(
                "ALTER TABLE qa_audit_records "
                "ADD COLUMN coexistence_conflict_count INTEGER NOT NULL DEFAULT 0"
            )

    def journal_mode(self) -> str:
        with self.read_connection() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    def compute_corpus_digest(self, conn: sqlite3.Connection) -> str:
        rows = conn.execute(
            """
            SELECT clause_id, revision_no, status, effective_from,
                   COALESCE(effective_until, ''), COALESCE(superseded_by, '')
            FROM tender_clauses
            ORDER BY clause_id ASC
            """
        ).fetchall()
        joined = "|".join(
            f"{r['clause_id']}:{r['revision_no']}:{r['status']}:{r['effective_from']}:{r[4]}:{r[5]}"
            for r in rows
        )
        return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]
