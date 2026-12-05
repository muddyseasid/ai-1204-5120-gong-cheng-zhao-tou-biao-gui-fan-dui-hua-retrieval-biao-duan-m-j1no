"""招投标规范对话检索与标段密级版本失效 CLI 入口与端到端编排器。"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from tender_rag_vault.addendum_timeline_db import (
    AddendumPublishRequest,
    AddendumTimelineService,
    TenderClauseRecord,
)
from tender_rag_vault.bid_dialog_normalizer import BidDialogNormalizerService
from tender_rag_vault.bidding_qa_journal import BiddingQaJournalService
from tender_rag_vault.clause_dual_retriever import ClauseDualRetrieverService
from tender_rag_vault.core import TenderWalDatabase, load_policy_config
from tender_rag_vault.expired_term_shield import ExpiredTermShieldService
from tender_rag_vault.lot_secret_acl_gate import LotSecretAclGateService
from tender_rag_vault.verified_answer_forge import VerifiedAnswerForgeService


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


class TenderVaultPipeline:
    """串联 M1..M7 模块的端到端招投标评标问答与版本传播编排器。"""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
    ) -> None:
        resolved_policy = load_policy_config(policy_path)
        self.db = TenderWalDatabase(db_path=db_path, policy=resolved_policy)
        self.normalizer = BidDialogNormalizerService()
        self.timeline = AddendumTimelineService(self.db)
        self.acl_gate = LotSecretAclGateService(self.timeline)
        self.retriever = ClauseDualRetrieverService(self.normalizer)
        self.shield = ExpiredTermShieldService(self.timeline)
        self.forge = VerifiedAnswerForgeService(self.normalizer)
        self.journal = BiddingQaJournalService(
            db=self.db,
            timeline_service=self.timeline,
            acl_service=self.acl_gate,
            shield_service=self.shield,
            forge_service=self.forge,
        )

    def seed_from_file(self, corpus_path: str | Path) -> dict[str, Any]:
        payload = json.loads(Path(corpus_path).read_text(encoding="utf-8"))
        token = self.timeline.seed_corpus(payload)
        return {"corpus": payload, "version_token": token.to_dict()}

    def ask(
        self,
        principal_id: str,
        query: str,
        bid_opening_time: str,
        lot_code: str | None = None,
        history: Sequence[str] = (),
        session_id: str = "SESS-CLI",
        top_k: int | None = None,
    ) -> dict[str, Any]:
        """执行 M1→M2→M4→M5→M6→M7 完整评标问答与合规审计流水线。"""
        version_token = self.timeline.current_version_token()
        resolved_query = self.normalizer.resolve_query(
            current_query=query,
            history=history,
            explicit_lot_code=lot_code,
        )
        effective_lot = resolved_query.detected_lot_code or (lot_code.upper() if lot_code else "UNSPECIFIED")

        acl_decision = self.acl_gate.filter_for_principal(
            principal_id=principal_id,
            requested_lot_code=None if effective_lot == "UNSPECIFIED" else effective_lot,
            request_id=session_id,
            version_token=version_token,
        )
        retrieval_outcome = self.retriever.retrieve(
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            version_token=version_token,
            top_k=top_k,
            bid_opening_time=bid_opening_time,
        )
        retrieved_clauses = tuple(hit.clause for hit in retrieval_outcome.hits)
        shield_report = self.shield.shield_candidates(
            candidates=retrieved_clauses,
            bid_opening_time=bid_opening_time,
            version_token=version_token,
        )
        sheet = self.forge.forge_answer_sheet(
            session_id=session_id,
            principal_id=principal_id,
            lot_code=effective_lot,
            bid_opening_time=bid_opening_time,
            resolved_query=resolved_query,
            acl_decision=acl_decision,
            retrieval_outcome=retrieval_outcome,
            shield_report=shield_report,
            version_token=version_token,
        )
        audit_entry, compliance = self.journal.audit_and_record(sheet)
        return {
            "version_token": version_token.to_dict(),
            "resolved_query": resolved_query.to_dict(),
            "acl_decision": acl_decision.to_dict(),
            "retrieval": retrieval_outcome.to_dict(),
            "temporal_shield": shield_report.to_dict(),
            "answer_sheet": sheet.to_dict(),
            "compliance": compliance.to_dict(),
            "audit_id": audit_entry.audit_id,
        }


def run_demo_scenario(
    corpus_path: Path,
    policy_path: Path,
    db_path: Path | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="tender_demo_") as tmp_dir:
        actual_db = db_path if db_path is not None else Path(tmp_dir) / "demo_vault.db"
        pipeline = TenderVaultPipeline(db_path=actual_db, policy_path=policy_path)
        seeded = pipeline.seed_from_file(corpus_path)
        corpus = seeded["corpus"]

        results: list[dict[str, Any]] = []
        for dialog in corpus.get("dialogs", []):
            outcome = pipeline.ask(
                principal_id=dialog["principal_id"],
                query=dialog["current_query"],
                bid_opening_time=dialog["bid_opening_time"],
                lot_code=dialog.get("lot_code"),
                history=dialog.get("history", []),
                session_id=dialog["session_id"],
            )
            results.append(outcome)

        export_path = Path(tmp_dir) / "demo_audit_dossier.json"
        export_receipt = pipeline.journal.export_journal(export_path)
        return {
            "scenario": "demo",
            "project_code": corpus.get("project_code"),
            "journal_mode": pipeline.db.journal_mode(),
            "version_token": pipeline.timeline.current_version_token().to_dict(),
            "dialog_results": results,
            "compliance_summary": pipeline.journal.compliance_summary(),
            "export_receipt": export_receipt.to_dict(),
        }


def run_degraded_scenario(
    degraded_path: Path,
    policy_path: Path,
    db_path: Path | None = None,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="tender_degraded_") as tmp_dir:
        actual_db = db_path if db_path is not None else Path(tmp_dir) / "degraded_vault.db"
        pipeline = TenderVaultPipeline(db_path=actual_db, policy_path=policy_path)
        seeded = pipeline.seed_from_file(degraded_path)
        corpus = seeded["corpus"]

        case_results: list[dict[str, Any]] = []
        for case in corpus.get("degraded_cases", []):
            outcome = pipeline.ask(
                principal_id=case["principal_id"],
                query=case["current_query"],
                bid_opening_time=case["bid_opening_time"],
                lot_code=case.get("lot_code"),
                history=case.get("history", []),
                session_id=case["case_id"],
            )
            case_results.append(
                {
                    "case_id": case["case_id"],
                    "verdict": outcome["answer_sheet"]["verdict"],
                    "refusal_reason": outcome["answer_sheet"]["refusal_reason"],
                    "cited_clause_ids": outcome["answer_sheet"]["cited_clause_ids"],
                    "shielded_expired_clause_ids": outcome["answer_sheet"]["shielded_expired_clause_ids"],
                    "compliance": outcome["compliance"],
                }
            )

        return {
            "scenario": "degraded",
            "project_code": corpus.get("project_code"),
            "journal_mode": pipeline.db.journal_mode(),
            "cases": case_results,
            "compliance_summary": pipeline.journal.compliance_summary(),
        }


def build_parser() -> argparse.ArgumentParser:
    root = default_project_root()
    parser = argparse.ArgumentParser(
        prog="tender_rag_vault",
        description="工程招投标规范对话检索与标段密级版本失效 CLI",
    )
    parser.add_argument(
        "--policy",
        default=str(root / "configs/tender_rag_policy.json"),
        help="策略配置文件路径",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="运行正常招投标评标多轮对话演示并输出 JSON")
    p_demo.add_argument("--corpus", default=str(root / "sample_data/metro_bidding_corpus.json"))
    p_demo.add_argument("--db", default=None)

    p_deg = sub.add_parser("degraded", help="运行退化与异常权限/脏文本演练并输出 JSON")
    p_deg.add_argument("--corpus", default=str(root / "sample_data/degraded_bidding_incidents.json"))
    p_deg.add_argument("--db", default=None)

    p_ask = sub.add_parser("ask", help="执行单次评标规范追问并生成答疑依据单")
    p_ask.add_argument("--db", required=True)
    p_ask.add_argument("--corpus", default=None)
    p_ask.add_argument("--principal", required=True)
    p_ask.add_argument("--lot", default=None)
    p_ask.add_argument("--bid-opening", required=True)
    p_ask.add_argument("--query", required=True)
    p_ask.add_argument("--history", action="append", default=[])
    p_ask.add_argument("--session-id", default="SESS-CLI")

    p_pub = sub.add_parser("publish-addendum", help="以乐观锁提交新补遗版本并推进版本链")
    p_pub.add_argument("--db", required=True)
    p_pub.add_argument("--addendum-id", required=True)
    p_pub.add_argument("--project-code", default="GZ-METRO-L18-2026")
    p_pub.add_argument("--lot", required=True)
    p_pub.add_argument("--expected-edition", type=int, required=True)
    p_pub.add_argument("--effective-from", required=True)
    p_pub.add_argument("--deadline", required=True)
    p_pub.add_argument("--supersedes", action="append", default=[])
    p_pub.add_argument("--clause-id", required=True)
    p_pub.add_argument("--security-level", default="BIDDER_ONLY")
    p_pub.add_argument("--boq", required=True)
    p_pub.add_argument("--chapter", default="补遗修订条款")
    p_pub.add_argument("--revision-no", type=int, default=2)
    p_pub.add_argument("--text", required=True)
    p_pub.add_argument("--notes", default="")
    p_pub.add_argument(
        "--overlap-mode",
        choices=("REJECT_BATCH", "MERGE_REVOKE_COVERED"),
        default="REJECT_BATCH",
        help="同标段同清单项时间窗重叠时的发版裁决方式",
    )
    p_pub.add_argument(
        "--origin",
        action="append",
        default=[],
        help="一废多补遗来源映射，格式 新条款id:原条款id，可重复传入",
    )

    p_exp = sub.add_parser("export-audit", help="原子导出审计台账 JSON")
    p_exp.add_argument("--db", required=True)
    p_exp.add_argument("--output", required=True)
    p_exp.add_argument("--lot", default=None)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    policy_path = Path(args.policy)

    if args.command == "demo":
        payload = run_demo_scenario(
            corpus_path=Path(args.corpus),
            policy_path=policy_path,
            db_path=Path(args.db) if args.db else None,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "degraded":
        payload = run_degraded_scenario(
            degraded_path=Path(args.corpus),
            policy_path=policy_path,
            db_path=Path(args.db) if args.db else None,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "ask":
        pipeline = TenderVaultPipeline(db_path=args.db, policy_path=policy_path)
        if args.corpus:
            pipeline.seed_from_file(args.corpus)
        payload = pipeline.ask(
            principal_id=args.principal,
            query=args.query,
            bid_opening_time=args.bid_opening,
            lot_code=args.lot,
            history=args.history,
            session_id=args.session_id,
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "publish-addendum":
        pipeline = TenderVaultPipeline(db_path=args.db, policy_path=policy_path)
        new_clause = TenderClauseRecord(
            clause_id=args.clause_id,
            lot_code=args.lot.upper(),
            security_level=args.security_level.upper(),
            boq_code=args.boq,
            chapter_ref=args.chapter,
            revision_no=args.revision_no,
            effective_from=args.effective_from,
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text=args.text,
        )
        origin_map: dict[str, str] = {}
        for pair in args.origin:
            if ":" not in pair:
                raise SystemExit(f"--origin 必须为 新条款id:原条款id 格式，收到: {pair}")
            new_id, old_id = pair.split(":", 1)
            origin_map[new_id.strip()] = old_id.strip()
        receipt = pipeline.timeline.publish_addendum(
            AddendumPublishRequest(
                addendum_id=args.addendum_id,
                project_code=args.project_code,
                lot_code=args.lot.upper(),
                expected_edition_no=args.expected_edition,
                effective_from=args.effective_from,
                bid_opening_deadline=args.deadline,
                supersedes_clause_ids=tuple(args.supersedes),
                replacement_clauses=(new_clause,),
                notes=args.notes,
                supersession_map=origin_map,
                overlap_resolution_mode=args.overlap_mode,
            )
        )
        print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
        return 0

    if args.command == "export-audit":
        pipeline = TenderVaultPipeline(db_path=args.db, policy_path=policy_path)
        receipt = pipeline.journal.export_journal(args.output, lot_code=args.lot)
        print(json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
