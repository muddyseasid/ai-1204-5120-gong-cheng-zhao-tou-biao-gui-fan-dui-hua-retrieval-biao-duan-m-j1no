"""M7 核心台账引擎：零越权零失效核验、SQLite WAL 审计落盘与原子 JSON 导出。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from tender_rag_vault.addendum_timeline_db.service import AddendumTimelineService
from tender_rag_vault.core import TenderWalDatabase, atomic_write_json, utc_now_iso
from tender_rag_vault.expired_term_shield.service import ExpiredTermShieldService
from tender_rag_vault.lot_secret_acl_gate.service import LotSecretAclGateService
from tender_rag_vault.verified_answer_forge.contracts import TenderAnswerSheet
from tender_rag_vault.verified_answer_forge.service import VerifiedAnswerForgeService

from .contracts import AuditRecordEntry, ComplianceCheckResult, JournalExportReceipt


def verify_sheet_compliance(
    sheet: TenderAnswerSheet,
    timeline_service: AddendumTimelineService,
    acl_service: LotSecretAclGateService,
    shield_service: ExpiredTermShieldService,
    forge_service: VerifiedAnswerForgeService,
) -> ComplianceCheckResult:
    """独立核验依据单：每条引文必须满足标段密级零越权、开标时点零失效、原文偏移零错位。"""
    token = timeline_service.current_version_token()
    clause_map = {c.clause_id: c for c in timeline_service.list_clauses()}

    leaked: list[str] = []
    expired: list[str] = []

    for cit in sheet.citations:
        permitted, _ = acl_service.is_clause_permitted(
            principal_id=sheet.principal_id,
            clause_id=cit.clause_id,
            requested_lot_code=sheet.lot_code,
            version_token=token,
        )
        if not permitted:
            leaked.append(cit.clause_id)

        verdict = shield_service.inspect_clause(
            clause_id=cit.clause_id,
            bid_opening_time=sheet.bid_opening_time,
            version_token=token,
        )
        if verdict is None or not verdict.is_valid:
            expired.append(cit.clause_id)

    # 并存冲突对账：同标段同清单项同密级在开标时点并行有效不得判作正常结果。
    # 独立全库巡检，不依赖最终是否生成引文（M6 可能已因冲突拒答而引文为空）。
    conflict_groups = shield_service.scan_coexistence_conflicts(
        bid_opening_time=sheet.bid_opening_time,
        lot_code=sheet.lot_code,
        version_token=token,
    )
    lot_conflict_ids = tuple(
        sorted({cid for grp in conflict_groups for cid in grp.coexisting_clause_ids})
    )
    cited_set = set(sheet.cited_clause_ids())
    cited_conflicts = tuple(cid for cid in lot_conflict_ids if cid in cited_set)

    _, offset_errors = forge_service.verify_sheet_citations(sheet, clause_map)
    # 引文命中冲突直接失败；即便 M6 已拒答（无引文），标段内存在未闭合并存冲突同样不得判合规
    has_lot_conflict = bool(lot_conflict_ids)
    passed = (
        (not leaked)
        and (not expired)
        and (not offset_errors)
        and (not cited_conflicts)
        and (not has_lot_conflict)
    )
    return ComplianceCheckResult(
        passed=passed,
        checked_citations=len(sheet.citations),
        leaked_clause_ids=tuple(leaked),
        expired_clause_ids=tuple(expired),
        offset_mismatch_ids=tuple(offset_errors),
        coexistence_conflict_ids=lot_conflict_ids,
    )


def _row_to_entry(row: sqlite3.Row) -> AuditRecordEntry:
    return AuditRecordEntry(
        audit_id=str(row["audit_id"]),
        session_id=str(row["session_id"]),
        principal_id=str(row["principal_id"]),
        lot_code=str(row["lot_code"]),
        bid_opening_time=str(row["bid_opening_time"]),
        addendum_edition=int(row["addendum_edition"]),
        acl_edition=int(row["acl_edition"]),
        policy_hash=str(row["policy_hash"]),
        query_text=str(row["query_text"]),
        resolved_query=str(row["resolved_query"]),
        verdict=str(row["verdict"]),
        cited_clause_ids=tuple(json.loads(str(row["cited_clause_ids_json"]))),
        leaked_count=int(row["leaked_count"]),
        expired_count=int(row["expired_count"]),
        offset_mismatch_count=int(row["offset_mismatch_count"]),
        coexistence_conflict_count=int(row["coexistence_conflict_count"]),
        created_at=str(row["created_at"]),
        payload=json.loads(str(row["payload_json"])),
    )


class BiddingAuditLedger:
    """基于 SQLite WAL 的评标答疑审计台账与原子化导出账本。"""

    def __init__(self, db: TenderWalDatabase) -> None:
        self._db = db

    def append_record(
        self,
        sheet: TenderAnswerSheet,
        compliance: ComplianceCheckResult,
    ) -> AuditRecordEntry:
        audit_id = f"AUD-{uuid.uuid4().hex[:12].upper()}"
        created_at = utc_now_iso()
        payload = {
            "sheet": sheet.to_dict(),
            "compliance": compliance.to_dict(),
        }
        cited_ids = sheet.cited_clause_ids()
        with self._db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO qa_audit_records (
                    audit_id, session_id, principal_id, lot_code, bid_opening_time,
                    addendum_edition, acl_edition, policy_hash, query_text, resolved_query,
                    verdict, cited_clause_ids_json, leaked_count, expired_count,
                    offset_mismatch_count, coexistence_conflict_count, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    audit_id,
                    sheet.session_id,
                    sheet.principal_id,
                    sheet.lot_code,
                    sheet.bid_opening_time,
                    sheet.addendum_edition,
                    sheet.acl_edition,
                    sheet.policy_hash,
                    sheet.raw_query,
                    sheet.resolved_query,
                    sheet.verdict,
                    json.dumps(list(cited_ids), ensure_ascii=False),
                    compliance.leaked_count,
                    compliance.expired_count,
                    compliance.offset_mismatch_count,
                    compliance.coexistence_conflict_count,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )
        return AuditRecordEntry(
            audit_id=audit_id,
            session_id=sheet.session_id,
            principal_id=sheet.principal_id,
            lot_code=sheet.lot_code,
            bid_opening_time=sheet.bid_opening_time,
            addendum_edition=sheet.addendum_edition,
            acl_edition=sheet.acl_edition,
            policy_hash=sheet.policy_hash,
            query_text=sheet.raw_query,
            resolved_query=sheet.resolved_query,
            verdict=sheet.verdict,
            cited_clause_ids=cited_ids,
            leaked_count=compliance.leaked_count,
            expired_count=compliance.expired_count,
            offset_mismatch_count=compliance.offset_mismatch_count,
            coexistence_conflict_count=compliance.coexistence_conflict_count,
            created_at=created_at,
            payload=payload,
        )

    def query_records(
        self,
        lot_code: str | None = None,
        principal_id: str | None = None,
        limit: int = 100,
    ) -> list[AuditRecordEntry]:
        clauses: list[str] = []
        params: list[Any] = []
        if lot_code:
            clauses.append("lot_code = ?")
            params.append(lot_code.upper())
        if principal_id:
            clauses.append("principal_id = ?")
            params.append(principal_id)
        where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM qa_audit_records {where_sql} ORDER BY created_at ASC, audit_id ASC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [_row_to_entry(r) for r in rows]

    def summarize(self) -> dict[str, Any]:
        entries = self.query_records(limit=10000)
        total = len(entries)
        grounded = sum(1 for e in entries if e.verdict == "GROUNDED")
        refused = total - grounded
        total_leaked = sum(e.leaked_count for e in entries)
        total_expired = sum(e.expired_count for e in entries)
        total_offset_err = sum(e.offset_mismatch_count for e in entries)
        total_conflict = sum(e.coexistence_conflict_count for e in entries)
        return {
            "total_records": total,
            "grounded_count": grounded,
            "refused_count": refused,
            "total_leaked_citations": total_leaked,
            "total_expired_citations": total_expired,
            "total_offset_mismatches": total_offset_err,
            "total_coexistence_conflicts": total_conflict,
            "zero_leak_invariant": total_leaked == 0,
            "zero_expired_invariant": total_expired == 0,
            "zero_offset_mismatch_invariant": total_offset_err == 0,
            "zero_coexistence_conflict_invariant": total_conflict == 0,
        }

    def export_atomic_json(
        self,
        target_path: str | Path,
        lot_code: str | None = None,
    ) -> JournalExportReceipt:
        entries = self.query_records(lot_code=lot_code, limit=10000)
        exported_at = utc_now_iso()
        summary = self.summarize()
        document = {
            "exported_at": exported_at,
            "lot_filter": lot_code.upper() if lot_code else None,
            "compliance_summary": summary,
            "records": [entry.to_dict() for entry in entries],
        }
        dest = atomic_write_json(target_path, document)
        raw_bytes = dest.read_bytes()
        checksum = hashlib.sha256(raw_bytes).hexdigest()
        return JournalExportReceipt(
            export_path=str(dest),
            record_count=len(entries),
            zero_leak_verified=bool(summary["zero_leak_invariant"]),
            zero_expired_verified=bool(summary["zero_expired_invariant"]),
            exported_at=exported_at,
            sha256_checksum=checksum,
        )
