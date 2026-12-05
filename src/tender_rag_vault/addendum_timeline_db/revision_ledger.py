"""M3 核心账本引擎：SQLite WAL 乐观锁补遗推进、生效时间窗冲突校验与配置哈希重算。"""

from __future__ import annotations

import copy
import json
import sqlite3
from typing import Any, Sequence

from tender_rag_vault.core import (
    TenderWalDatabase,
    compute_config_hash,
    parse_utc_iso,
    utc_now_iso,
)

from .contracts import (
    AclGrantRecord,
    AddendumCommitReceipt,
    AddendumPublishRequest,
    RevisionConflictError,
    TenderClauseRecord,
    TimelineWindowConflictError,
    VaultVersionToken,
)


def _row_to_clause(row: sqlite3.Row) -> TenderClauseRecord:
    return TenderClauseRecord(
        clause_id=str(row["clause_id"]),
        lot_code=str(row["lot_code"]),
        security_level=str(row["security_level"]),
        boq_code=str(row["boq_code"]),
        chapter_ref=str(row["chapter_ref"]),
        revision_no=int(row["revision_no"]),
        effective_from=str(row["effective_from"]),
        effective_until=str(row["effective_until"]) if row["effective_until"] else None,
        superseded_by=str(row["superseded_by"]) if row["superseded_by"] else None,
        status=str(row["status"]),
        raw_text=str(row["raw_text"]),
    )


def _row_to_grant(row: sqlite3.Row) -> AclGrantRecord:
    lots = json.loads(str(row["allowed_lots_json"]))
    return AclGrantRecord(
        grant_id=str(row["grant_id"]),
        principal_id=str(row["principal_id"]),
        role_name=str(row["role_name"]),
        allowed_lots=tuple(str(item).upper() for item in lots),
        max_security_level=str(row["max_security_level"]).upper(),
        acl_edition_no=int(row["acl_edition_no"]),
    )


class AddendumRevisionLedger:
    """基于 SQLite WAL 的补遗版本链、ACL 授权与策略状态账本。"""

    def __init__(self, db: TenderWalDatabase) -> None:
        self._db = db

    def read_version_token(self) -> VaultVersionToken:
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT edition_no, acl_edition_no, policy_hash, policy_json, updated_at
                FROM vault_state_meta WHERE state_key = 'global'
                """
            ).fetchone()
            assert row is not None
            return VaultVersionToken(
                edition_no=int(row["edition_no"]),
                acl_edition_no=int(row["acl_edition_no"]),
                policy_hash=str(row["policy_hash"]),
                policy=json.loads(str(row["policy_json"])),
                updated_at=str(row["updated_at"]),
            )

    def _read_meta_in_tx(self, conn: sqlite3.Connection) -> tuple[int, int, dict[str, Any]]:
        row = conn.execute(
            "SELECT edition_no, acl_edition_no, policy_json FROM vault_state_meta WHERE state_key = 'global'"
        ).fetchone()
        assert row is not None
        return int(row["edition_no"]), int(row["acl_edition_no"]), json.loads(str(row["policy_json"]))

    def _commit_meta_in_tx(
        self,
        conn: sqlite3.Connection,
        edition_no: int,
        acl_edition_no: int,
        policy: dict[str, Any],
    ) -> tuple[str, str]:
        corpus_digest = self._db.compute_corpus_digest(conn)
        policy_hash = compute_config_hash(policy, edition_no, acl_edition_no, corpus_digest)
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE vault_state_meta
            SET edition_no = ?, acl_edition_no = ?, policy_hash = ?, policy_json = ?, updated_at = ?
            WHERE state_key = 'global'
            """,
            (
                edition_no,
                acl_edition_no,
                policy_hash,
                json.dumps(policy, ensure_ascii=False, sort_keys=True),
                now,
            ),
        )
        return policy_hash, now

    def upsert_clauses(self, clauses: Sequence[TenderClauseRecord]) -> VaultVersionToken:
        with self._db.write_transaction() as conn:
            edition_no, acl_edition_no, policy = self._read_meta_in_tx(conn)
            now = utc_now_iso()
            for clause in clauses:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tender_clauses (
                        clause_id, lot_code, security_level, boq_code, chapter_ref,
                        revision_no, effective_from, effective_until, superseded_by,
                        status, raw_text, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_id,
                        clause.lot_code.upper(),
                        clause.security_level.upper(),
                        clause.boq_code,
                        clause.chapter_ref,
                        int(clause.revision_no),
                        clause.effective_from,
                        clause.effective_until,
                        clause.superseded_by,
                        clause.status.upper(),
                        clause.raw_text,
                        now,
                    ),
                )
            new_edition = edition_no + 1
            new_hash, updated_at = self._commit_meta_in_tx(conn, new_edition, acl_edition_no, policy)
            return VaultVersionToken(
                edition_no=new_edition,
                acl_edition_no=acl_edition_no,
                policy_hash=new_hash,
                policy=policy,
                updated_at=updated_at,
            )

    def upsert_acl_grant(
        self,
        grant: AclGrantRecord,
        expected_acl_edition: int | None = None,
    ) -> VaultVersionToken:
        with self._db.write_transaction() as conn:
            edition_no, acl_edition_no, policy = self._read_meta_in_tx(conn)
            if expected_acl_edition is not None and acl_edition_no != expected_acl_edition:
                raise RevisionConflictError(
                    expected_edition=expected_acl_edition,
                    actual_edition=acl_edition_no,
                    detail="ACL 授权版本冲突",
                )
            new_acl_edition = acl_edition_no + 1
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO lot_acl_grants (
                    grant_id, principal_id, role_name, allowed_lots_json,
                    max_security_level, acl_edition_no, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(principal_id) DO UPDATE SET
                    grant_id = excluded.grant_id,
                    role_name = excluded.role_name,
                    allowed_lots_json = excluded.allowed_lots_json,
                    max_security_level = excluded.max_security_level,
                    acl_edition_no = excluded.acl_edition_no,
                    updated_at = excluded.updated_at
                """,
                (
                    grant.grant_id,
                    grant.principal_id,
                    grant.role_name,
                    json.dumps([lot.upper() for lot in grant.allowed_lots], ensure_ascii=False),
                    grant.max_security_level.upper(),
                    new_acl_edition,
                    now,
                ),
            )
            new_hash, updated_at = self._commit_meta_in_tx(conn, edition_no, new_acl_edition, policy)
            return VaultVersionToken(
                edition_no=edition_no,
                acl_edition_no=new_acl_edition,
                policy_hash=new_hash,
                policy=policy,
                updated_at=updated_at,
            )

    def publish_addendum(self, req: AddendumPublishRequest) -> AddendumCommitReceipt:
        """在 SQLite WAL 事务内校验乐观锁、时间窗与替代链无环后提交补遗。"""
        eff_dt = parse_utc_iso(req.effective_from)
        deadline_dt = parse_utc_iso(req.bid_opening_deadline)
        if eff_dt is None or deadline_dt is None:
            raise TimelineWindowConflictError("补遗生效时点或开标截止时点格式非法")
        if eff_dt > deadline_dt and not req.allow_post_deadline_extension:
            raise TimelineWindowConflictError(
                f"补遗生效时间 {req.effective_from} 晚于开标截止时间 {req.bid_opening_deadline}"
            )

        with self._db.write_transaction() as conn:
            edition_no, acl_edition_no, policy = self._read_meta_in_tx(conn)
            if edition_no != req.expected_edition_no:
                raise RevisionConflictError(
                    expected_edition=req.expected_edition_no,
                    actual_edition=edition_no,
                    detail=f"addendum={req.addendum_id}",
                )

            existing_map: dict[str, TenderClauseRecord] = {}
            for row in conn.execute("SELECT * FROM tender_clauses").fetchall():
                rec = _row_to_clause(row)
                existing_map[rec.clause_id] = rec

            replacement_ids = tuple(c.clause_id for c in req.replacement_clauses)
            primary_replacement = replacement_ids[0] if replacement_ids else None

            for old_id in req.supersedes_clause_ids:
                if old_id not in existing_map:
                    raise TimelineWindowConflictError(f"被替代条款不存在: {old_id}")
                old_rec = existing_map[old_id]
                if old_rec.lot_code != req.lot_code.upper():
                    raise TimelineWindowConflictError(
                        f"跨标段替代冲突: 补遗属于 {req.lot_code}, 条款 {old_id} 属于 {old_rec.lot_code}"
                    )
                old_eff = parse_utc_iso(old_rec.effective_from)
                if old_eff is not None and eff_dt < old_eff:
                    raise TimelineWindowConflictError(
                        f"补遗生效时间窗倒挂: {req.effective_from} 早于旧条款生效时间 {old_rec.effective_from}"
                    )
                if primary_replacement == old_id:
                    raise TimelineWindowConflictError(f"条款替代链自环冲突: {old_id}")

            # 检查拟写入替代链是否成环
            projected_links = {cid: rec.superseded_by for cid, rec in existing_map.items()}
            for old_id in req.supersedes_clause_ids:
                projected_links[old_id] = primary_replacement
            for rep in req.replacement_clauses:
                projected_links[rep.clause_id] = rep.superseded_by
            self._assert_no_supersession_cycle(projected_links)

            now = utc_now_iso()
            for rep in req.replacement_clauses:
                if rep.lot_code.upper() != req.lot_code.upper():
                    raise TimelineWindowConflictError(
                        f"新条款 {rep.clause_id} 标段 {rep.lot_code} 与补遗标段 {req.lot_code} 不一致"
                    )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO tender_clauses (
                        clause_id, lot_code, security_level, boq_code, chapter_ref,
                        revision_no, effective_from, effective_until, superseded_by,
                        status, raw_text, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rep.clause_id,
                        rep.lot_code.upper(),
                        rep.security_level.upper(),
                        rep.boq_code,
                        rep.chapter_ref,
                        int(rep.revision_no),
                        rep.effective_from,
                        rep.effective_until,
                        rep.superseded_by,
                        rep.status.upper(),
                        rep.raw_text,
                        now,
                    ),
                )

            for old_id in req.supersedes_clause_ids:
                conn.execute(
                    """
                    UPDATE tender_clauses
                    SET status = 'SUPERSEDED', effective_until = ?, superseded_by = ?
                    WHERE clause_id = ?
                    """,
                    (req.effective_from, primary_replacement, old_id),
                )

            new_edition = edition_no + 1
            conn.execute(
                """
                INSERT INTO addendum_revisions (
                    addendum_id, project_code, lot_code, edition_no, parent_edition_no,
                    effective_from, bid_opening_deadline, supersedes_json,
                    replacements_json, notes, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req.addendum_id,
                    req.project_code,
                    req.lot_code.upper(),
                    new_edition,
                    edition_no,
                    req.effective_from,
                    req.bid_opening_deadline,
                    json.dumps(list(req.supersedes_clause_ids), ensure_ascii=False),
                    json.dumps(list(replacement_ids), ensure_ascii=False),
                    req.notes,
                    now,
                ),
            )
            new_hash, committed_at = self._commit_meta_in_tx(conn, new_edition, acl_edition_no, policy)
            return AddendumCommitReceipt(
                addendum_id=req.addendum_id,
                previous_edition_no=edition_no,
                new_edition_no=new_edition,
                policy_hash=new_hash,
                superseded_ids=tuple(req.supersedes_clause_ids),
                inserted_ids=replacement_ids,
                committed_at=committed_at,
            )

    @staticmethod
    def _assert_no_supersession_cycle(links: dict[str, str | None]) -> None:
        for start_id in links:
            seen: set[str] = set()
            cursor: str | None = start_id
            while cursor is not None:
                if cursor in seen:
                    raise TimelineWindowConflictError(f"检测到条款替代链循环引用: {cursor}")
                seen.add(cursor)
                cursor = links.get(cursor)

    def update_policy(self, patch: dict[str, Any]) -> VaultVersionToken:
        """更新策略参数并立即推进版本号与配置哈希以触发下游缓存失效。"""
        with self._db.write_transaction() as conn:
            edition_no, acl_edition_no, policy = self._read_meta_in_tx(conn)
            updated_policy = copy.deepcopy(policy)
            for key, value in patch.items():
                if isinstance(value, dict) and isinstance(updated_policy.get(key), dict):
                    updated_policy[key].update(value)
                else:
                    updated_policy[key] = value
            new_edition = edition_no + 1
            new_hash, updated_at = self._commit_meta_in_tx(conn, new_edition, acl_edition_no, updated_policy)
            return VaultVersionToken(
                edition_no=new_edition,
                acl_edition_no=acl_edition_no,
                policy_hash=new_hash,
                policy=updated_policy,
                updated_at=updated_at,
            )

    def list_clauses(self, lot_code: str | None = None) -> list[TenderClauseRecord]:
        with self._db.read_connection() as conn:
            if lot_code:
                rows = conn.execute(
                    "SELECT * FROM tender_clauses WHERE lot_code = ? ORDER BY clause_id ASC",
                    (lot_code.upper(),),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM tender_clauses ORDER BY clause_id ASC").fetchall()
            return [_row_to_clause(row) for row in rows]

    def get_clause(self, clause_id: str) -> TenderClauseRecord | None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM tender_clauses WHERE clause_id = ?",
                (clause_id,),
            ).fetchone()
            return _row_to_clause(row) if row else None

    def list_acl_grants(self) -> list[AclGrantRecord]:
        with self._db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM lot_acl_grants ORDER BY principal_id ASC").fetchall()
            return [_row_to_grant(row) for row in rows]

    def get_acl_grant(self, principal_id: str) -> AclGrantRecord | None:
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM lot_acl_grants WHERE principal_id = ?",
                (principal_id,),
            ).fetchone()
            return _row_to_grant(row) if row else None

    def list_addenda(self) -> list[dict[str, Any]]:
        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM addendum_revisions ORDER BY edition_no ASC, addendum_id ASC"
            ).fetchall()
            return [
                {
                    "addendum_id": str(r["addendum_id"]),
                    "project_code": str(r["project_code"]),
                    "lot_code": str(r["lot_code"]),
                    "edition_no": int(r["edition_no"]),
                    "parent_edition_no": int(r["parent_edition_no"]),
                    "effective_from": str(r["effective_from"]),
                    "bid_opening_deadline": str(r["bid_opening_deadline"]),
                    "supersedes": json.loads(str(r["supersedes_json"])),
                    "replacements": json.loads(str(r["replacements_json"])),
                    "notes": str(r["notes"]),
                    "published_at": str(r["published_at"]),
                }
                for r in rows
            ]
