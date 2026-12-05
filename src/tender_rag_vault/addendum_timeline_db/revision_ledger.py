"""M3 核心账本引擎：SQLite WAL 乐观锁补遗推进、生效时间窗冲突校验与配置哈希重算。"""

from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime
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
    CoexistenceConflict,
    OVERLAP_MODE_MERGE_REVOKE,
    OVERLAP_MODE_REJECT_BATCH,
    OVERLAP_RESOLUTION_MODES,
    RevisionConflictError,
    SupersessionTraceabilityError,
    TenderClauseRecord,
    TimelineWindowConflictError,
    OverlapWindowConflictError,
    VaultVersionToken,
)


#: 旧条款 -> 承接它的新条款；纯废止型补遗允许值为 None
OriginMap = dict[str, str | None]


def _window_of(record: TenderClauseRecord) -> tuple[datetime, datetime | None]:
    start = parse_utc_iso(record.effective_from)
    end = parse_utc_iso(record.effective_until) if record.effective_until else None
    if start is None:
        raise TimelineWindowConflictError(f"条款 {record.clause_id} 生效时点格式非法")
    return start, end


def _intersect_windows(
    first: tuple[datetime, datetime | None],
    second: tuple[datetime, datetime | None],
) -> tuple[datetime, datetime] | None:
    """返回两个半开生效时间窗 [from, until) 的交集；无交集或仅端点相接返回 None。"""
    lo = max(first[0], second[0])
    first_end = first[1]
    second_end = second[1]
    if first_end is None and second_end is None:
        hi: datetime | None = None
    elif first_end is None:
        hi = second_end
    elif second_end is None:
        hi = first_end
    else:
        hi = min(first_end, second_end)
    if hi is not None and lo >= hi:
        return None
    if hi is None:
        # 两条均为开放窗口时以较晚生效时点构造交集上界占位（开标时点判定另行确认）
        hi = lo
    return lo, hi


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
        """在 SQLite WAL 事务内校验乐观锁、时间窗、替代链无环与并存重叠后提交补遗。"""
        eff_dt = parse_utc_iso(req.effective_from)
        deadline_dt = parse_utc_iso(req.bid_opening_deadline)
        if eff_dt is None or deadline_dt is None:
            raise TimelineWindowConflictError("补遗生效时点或开标截止时点格式非法")
        if eff_dt > deadline_dt and not req.allow_post_deadline_extension:
            raise TimelineWindowConflictError(
                f"补遗生效时间 {req.effective_from} 晚于开标截止时间 {req.bid_opening_deadline}"
            )
        if req.overlap_resolution_mode not in OVERLAP_RESOLUTION_MODES:
            raise TimelineWindowConflictError(
                f"未知的重叠裁决方式: {req.overlap_resolution_mode}"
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

            # 1) 显式来源映射校验：每条新条款都必须能映射到被废止的原条款
            origin_map = self._build_origin_map(req, replacement_ids, primary_replacement)
            self._assert_replacement_traceability(
                req=req,
                origin_map=origin_map,
                existing_map=existing_map,
                primary_replacement=primary_replacement,
            )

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

            for rep in req.replacement_clauses:
                if rep.lot_code.upper() != req.lot_code.upper():
                    raise TimelineWindowConflictError(
                        f"新条款 {rep.clause_id} 标段 {rep.lot_code} 与补遗标段 {req.lot_code} 不一致"
                    )
                if rep.clause_id in existing_map and rep.clause_id not in req.supersedes_clause_ids:
                    raise TimelineWindowConflictError(
                        f"新条款 {rep.clause_id} 已存在且未在本补遗废止关系中声明，禁止覆盖写"
                    )

            # 2) 同标段同清单项生效时间窗重叠检测：防止新旧条款在开标时点并行有效
            conflicts = self._detect_coexistence_conflicts(
                req=req,
                existing_map=existing_map,
                deadline_dt=deadline_dt,
            )
            merged_revoke_ids: tuple[str, ...] = ()
            if conflicts:
                if req.overlap_resolution_mode == OVERLAP_MODE_REJECT_BATCH:
                    raise OverlapWindowConflictError(
                        conflicts=conflicts,
                        detail="发版入口裁决整批退回，请补齐废止关系后重新提交",
                        resolution_hint=OVERLAP_MODE_REJECT_BATCH,
                    )
                # MERGE_REVOKE_COVERED：把被覆盖条款并入本补遗一并废止，并补齐来源链
                merged_revoke_ids, origin_map = self._merge_covered_clauses(
                    conflicts=conflicts,
                    req=req,
                    origin_map=origin_map,
                    existing_map=existing_map,
                )

            all_superseded = tuple(dict.fromkeys((*req.supersedes_clause_ids, *merged_revoke_ids)))

            # 3) 检查拟写入替代链是否成环（每条旧条款指向各自承接的新条款）
            projected_links = {cid: rec.superseded_by for cid, rec in existing_map.items()}
            for old_id in all_superseded:
                projected_links[old_id] = origin_map[old_id]
            for rep in req.replacement_clauses:
                projected_links[rep.clause_id] = rep.superseded_by
            self._assert_no_supersession_cycle(projected_links)

            now = utc_now_iso()
            for rep in req.replacement_clauses:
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

            for old_id in all_superseded:
                conn.execute(
                    """
                    UPDATE tender_clauses
                    SET status = 'SUPERSEDED', effective_until = ?, superseded_by = ?
                    WHERE clause_id = ?
                    """,
                    (req.effective_from, origin_map.get(old_id), old_id),
                )

            new_edition = edition_no + 1
            conn.execute(
                """
                INSERT INTO addendum_revisions (
                    addendum_id, project_code, lot_code, edition_no, parent_edition_no,
                    effective_from, bid_opening_deadline, supersedes_json,
                    replacements_json, origin_map_json, merged_revoked_json,
                    overlap_resolution_mode, notes, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    req.addendum_id,
                    req.project_code,
                    req.lot_code.upper(),
                    new_edition,
                    edition_no,
                    req.effective_from,
                    req.bid_opening_deadline,
                    json.dumps(list(all_superseded), ensure_ascii=False),
                    json.dumps(list(replacement_ids), ensure_ascii=False),
                    json.dumps(dict(origin_map), ensure_ascii=False, sort_keys=True),
                    json.dumps(list(merged_revoke_ids), ensure_ascii=False),
                    req.overlap_resolution_mode,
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
                superseded_ids=all_superseded,
                inserted_ids=replacement_ids,
                committed_at=committed_at,
                origin_map=dict(origin_map),
                merged_revoked_ids=merged_revoke_ids,
                overlap_resolution_mode=req.overlap_resolution_mode,
            )

    @staticmethod
    def _build_origin_map(
        req: AddendumPublishRequest,
        replacement_ids: tuple[str, ...],
        primary_replacement: str | None,
    ) -> OriginMap:
        """归一化来源映射：旧条款 -> 承接它的新条款。"""
        declared = dict(req.supersession_map)
        if declared:
            # supersession_map 约定为 {新条款id: 旧条款id}，翻转为旧 -> 新
            origin_map: OriginMap = {}
            for new_id, old_id in declared.items():
                if new_id not in replacement_ids:
                    raise SupersessionTraceabilityError(
                        f"来源映射引用的新条款 {new_id} 不在本补遗新条款清单内"
                    )
                if old_id not in req.supersedes_clause_ids:
                    raise SupersessionTraceabilityError(
                        f"来源映射引用的原条款 {old_id} 不在废止条款集内"
                    )
                if old_id in origin_map and origin_map[old_id] != new_id:
                    raise SupersessionTraceabilityError(
                        f"原条款 {old_id} 被多条新条款同时声明承接，废止关系存在歧义"
                    )
                origin_map[old_id] = new_id
            missing = [old_id for old_id in req.supersedes_clause_ids if old_id not in origin_map]
            if missing:
                raise SupersessionTraceabilityError(
                    f"以下被废止条款未在来源映射中声明承接新条款，新条款来源链断裂: {missing}"
                )
            return origin_map
        # 未显式声明时仅允许单新条款承接全部旧条款（兼容历史单条补遗语义）
        if not replacement_ids:
            # 纯废止型补遗（无承接新条款）：不建立来源链，沿用历史时间窗/跨标段校验语义
            return {old_id: None for old_id in req.supersedes_clause_ids}
        if len(replacement_ids) > 1:
            raise SupersessionTraceabilityError(
                "一废多补遗必须通过 supersession_map 显式声明每条新条款的原条款来源"
            )
        if req.supersedes_clause_ids and primary_replacement is None:
            raise SupersessionTraceabilityError("声明了废止条款但未提供任何承接新条款")
        return {old_id: primary_replacement for old_id in req.supersedes_clause_ids}

    @staticmethod
    def _assert_replacement_traceability(
        req: AddendumPublishRequest,
        origin_map: OriginMap,
        existing_map: dict[str, TenderClauseRecord],
        primary_replacement: str | None,
    ) -> None:
        """每条新条款都要沿替代链追到原条款：映射目标必须存在且为被废止条款。"""
        if not req.replacement_clauses:
            return
        covered_new = {new_id for new_id in origin_map.values() if new_id is not None}
        orphan = [cid for cid in (c.clause_id for c in req.replacement_clauses) if cid not in covered_new]
        if orphan:
            raise SupersessionTraceabilityError(
                f"以下新条款追溯不到原条款来源（未承接任何废止条款）: {orphan}"
            )
        for old_id, new_id in origin_map.items():
            if old_id not in existing_map:
                raise TimelineWindowConflictError(f"被替代条款不存在: {old_id}")
            if new_id is None:
                raise SupersessionTraceabilityError(
                    f"原条款 {old_id} 的承接新条款为空，替代链断裂"
                )

    def _detect_coexistence_conflicts(
        self,
        req: AddendumPublishRequest,
        existing_map: dict[str, TenderClauseRecord],
        deadline_dt: datetime,
    ) -> tuple[CoexistenceConflict, ...]:
        """扫描同标段同清单项且同密级层级下，新条款与未废止旧 ACTIVE 条款的并行有效窗口。

        跨密级条款（通用条款 vs 绝密控制价）受众不同，属合法分层并存，不在此拦截范围。
        """
        lot = req.lot_code.upper()
        # 本补遗已显式废止的条款不再构成并存冲突
        declared_superseded = set(req.supersedes_clause_ids)
        conflicts: list[CoexistenceConflict] = []

        # 批内自冲突：同批两条新条款同 lot+boq+密级且窗口在开标时点重叠
        reps = tuple(req.replacement_clauses)
        for i in range(len(reps)):
            for j in range(i + 1, len(reps)):
                first, second = reps[i], reps[j]
                if (
                    first.lot_code.upper() == lot
                    and second.lot_code.upper() == lot
                    and first.boq_code == second.boq_code
                    and first.security_level.upper() == second.security_level.upper()
                ):
                    win_a, win_b = _window_of(first), _window_of(second)
                    overlap = _intersect_windows(win_a, win_b)
                    if overlap is not None:
                        overlap_lo, overlap_hi = overlap
                        open_a = win_a[1] is None or win_a[1] > deadline_dt
                        open_b = win_b[1] is None or win_b[1] > deadline_dt
                        conflicts.append(
                            CoexistenceConflict(
                                lot_code=lot,
                                boq_code=first.boq_code,
                                incumbent_clause_id=first.clause_id,
                                incumbent_effective_from=first.effective_from,
                                incumbent_effective_until=first.effective_until,
                                incoming_clause_id=second.clause_id,
                                incoming_effective_from=second.effective_from,
                                incoming_effective_until=second.effective_until,
                                overlap_from=overlap_lo.isoformat().replace("+00:00", "Z"),
                                overlap_until=overlap_hi.isoformat().replace("+00:00", "Z"),
                                at_bid_opening_deadline=bool(
                                    open_a and open_b and overlap_lo <= deadline_dt
                                ),
                            )
                        )

        for rep in req.replacement_clauses:
            rep_window = _window_of(rep)
            for inc in existing_map.values():
                if inc.clause_id in declared_superseded:
                    continue
                if inc.clause_id == rep.clause_id:
                    continue
                if inc.lot_code != lot or inc.boq_code != rep.boq_code:
                    continue
                if inc.security_level.upper() != rep.security_level.upper():
                    continue
                if inc.status.upper() != "ACTIVE":
                    continue
                inc_window = _window_of(inc)
                overlap = _intersect_windows(inc_window, rep_window)
                if overlap is None:
                    continue
                overlap_lo, overlap_hi = overlap
                # 半开窗口在开标截止时点仍同时有效（until 为空或严格晚于截止时点）
                incumbent_open = inc_window[1] is None or inc_window[1] > deadline_dt
                incoming_open = rep_window[1] is None or rep_window[1] > deadline_dt
                at_deadline = incumbent_open and incoming_open and overlap_lo <= deadline_dt
                conflicts.append(
                    CoexistenceConflict(
                        lot_code=lot,
                        boq_code=rep.boq_code,
                        incumbent_clause_id=inc.clause_id,
                        incumbent_effective_from=inc.effective_from,
                        incumbent_effective_until=inc.effective_until,
                        incoming_clause_id=rep.clause_id,
                        incoming_effective_from=rep.effective_from,
                        incoming_effective_until=rep.effective_until,
                        overlap_from=overlap_lo.isoformat().replace("+00:00", "Z"),
                        overlap_until=(
                            deadline_dt.isoformat().replace("+00:00", "Z")
                            if inc_window[1] is None and rep_window[1] is None
                            else overlap_hi.isoformat().replace("+00:00", "Z")
                        ),
                        at_bid_opening_deadline=at_deadline,
                    )
                )
        return tuple(conflicts)

    @staticmethod
    def _merge_covered_clauses(
        conflicts: Sequence[CoexistenceConflict],
        req: AddendumPublishRequest,
        origin_map: OriginMap,
        existing_map: dict[str, TenderClauseRecord],
    ) -> tuple[tuple[str, ...], OriginMap]:
        """MERGE_REVOKE_COVERED 裁决：被覆盖旧条款并入本补遗废止，承接新条款取同 boq 的新条款。"""
        merged = list(dict.fromkeys(c.incumbent_clause_id for c in conflicts))
        rep_by_boq: dict[str, str] = {}
        for rep in req.replacement_clauses:
            rep_by_boq.setdefault(rep.boq_code, rep.clause_id)
        enlarged = dict(origin_map)
        for conflict in conflicts:
            target = rep_by_boq.get(conflict.boq_code)
            if target is None:
                raise SupersessionTraceabilityError(
                    f"并入废止条款 {conflict.incumbent_clause_id} 找不到同清单项承接新条款"
                )
            prior = enlarged.get(conflict.incumbent_clause_id)
            if prior is not None and prior != target:
                raise SupersessionTraceabilityError(
                    f"被覆盖条款 {conflict.incumbent_clause_id} 承接关系冲突: {prior} vs {target}"
                )
            enlarged[conflict.incumbent_clause_id] = target
        # 并入的条款必须真实存在且为 ACTIVE
        for clause_id in merged:
            record = existing_map.get(clause_id)
            if record is None or record.status.upper() != "ACTIVE":
                raise TimelineWindowConflictError(
                    f"被覆盖条款 {clause_id} 不处于 ACTIVE 状态，无法并入补遗废止"
                )
        return tuple(merged), enlarged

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
                    "origin_map": json.loads(str(r["origin_map_json"] or "{}")),
                    "merged_revoked": json.loads(str(r["merged_revoked_json"] or "[]")),
                    "overlap_resolution_mode": str(r["overlap_resolution_mode"] or "REJECT_BATCH"),
                    "notes": str(r["notes"]),
                    "published_at": str(r["published_at"]),
                }
                for r in rows
            ]
