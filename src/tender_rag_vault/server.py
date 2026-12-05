"""纯标准库 ThreadingHTTPServer 诊断与业务 API 服务。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlparse

from tender_rag_vault.addendum_timeline_db import (
    AddendumPublishRequest,
    OVERLAP_MODE_REJECT_BATCH,
    RevisionConflictError,
    SupersessionTraceabilityError,
    TenderClauseRecord,
    TimelineWindowConflictError,
    OverlapWindowConflictError,
)
from tender_rag_vault.cli import TenderVaultPipeline, default_project_root
from tender_rag_vault.lot_secret_acl_gate import PrincipalAccessQuery

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与 WAL 版本探针"},
    {"method": "GET", "path": "/routes", "summary": "列出全部 HTTP 接口契约"},
    {"method": "GET", "path": "/api/v1/version", "summary": "读取当前补遗版本号、策略哈希与下游缓存遥测"},
    {"method": "GET", "path": "/api/v1/clauses", "summary": "查询当前招标规范条款（支持 lot 过滤）"},
    {"method": "GET", "path": "/api/v1/audit", "summary": "查询评标答疑审计台账与合规核验汇总"},
    {"method": "POST", "path": "/api/v1/dialog/normalize", "summary": "M1 多轮追问指代补全与原文偏移映射"},
    {"method": "POST", "path": "/api/v1/acl/filter", "summary": "M2 标段与底价密级 ACL 前置过滤（单条/拼批）"},
    {"method": "POST", "path": "/api/v1/addendum/publish", "summary": "M3 乐观锁提交补遗并推进版本链"},
    {"method": "POST", "path": "/api/v1/policy/update", "summary": "M3 更新策略配置并触发检索缓存失效"},
    {"method": "POST", "path": "/api/v1/qa/ask", "summary": "端到端评标规范检索、开标时点屏蔽与依据单合成"},
    {"method": "POST", "path": "/api/v1/audit/export", "summary": "M7 原子导出合规审计 JSON 台账"},
)


class TenderVaultHttpServer(ThreadingHTTPServer):
    """持有 TenderVaultPipeline 实例的多线程 HTTP 服务。"""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: TenderVaultPipeline,
        export_dir: Path,
    ) -> None:
        self.pipeline = pipeline
        self.export_dir = export_dir
        self.export_dir.mkdir(parents=True, exist_ok=True)
        super().__init__(server_address, TenderVaultRequestHandler)


class TenderVaultRequestHandler(BaseHTTPRequestHandler):
    """基于标准库 BaseHTTPRequestHandler 的 JSON API 路由处理器。"""

    server: TenderVaultHttpServer

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("请求体必须为 JSON 对象")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        qs = parse_qs(parsed.query)
        pipe = self.server.pipeline

        if route == "/healthz":
            token = pipe.timeline.current_version_token()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "journal_mode": pipe.db.journal_mode(),
                    "edition_no": token.edition_no,
                    "acl_edition_no": token.acl_edition_no,
                    "policy_hash": token.policy_hash,
                },
            )
            return

        if route == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
            return

        if route == "/api/v1/version":
            token = pipe.timeline.current_version_token()
            self._send_json(
                HTTPStatus.OK,
                {
                    "version_token": token.to_dict(),
                    "acl_snapshot": pipe.acl_gate.snapshot_stats(),
                    "retriever_cache": pipe.retriever.cache_stats(),
                    "shield_snapshot": pipe.shield.snapshot_stats(),
                },
            )
            return

        if route == "/api/v1/clauses":
            lot = qs.get("lot", [None])[0]
            clauses = pipe.timeline.list_clauses(lot_code=lot)
            self._send_json(
                HTTPStatus.OK,
                {
                    "count": len(clauses),
                    "clauses": [c.to_dict() for c in clauses],
                },
            )
            return

        if route == "/api/v1/audit":
            lot = qs.get("lot", [None])[0]
            principal = qs.get("principal_id", [None])[0]
            records = pipe.journal.list_audit_records(lot_code=lot, principal_id=principal)
            self._send_json(
                HTTPStatus.OK,
                {
                    "summary": pipe.journal.compliance_summary(),
                    "records": [r.to_dict() for r in records],
                },
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {route}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path
        pipe = self.server.pipeline

        try:
            body = self._read_json_body()
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"JSON 解析失败: {exc}"})
            return

        try:
            if route == "/api/v1/dialog/normalize":
                resolved = pipe.normalizer.resolve_query(
                    current_query=str(body.get("query", "")),
                    history=body.get("history", []),
                    explicit_lot_code=body.get("lot_code"),
                )
                self._send_json(HTTPStatus.OK, resolved.to_dict())
                return

            if route == "/api/v1/acl/filter":
                if "requests" in body and isinstance(body["requests"], list):
                    queries = [
                        PrincipalAccessQuery(
                            request_id=str(item.get("request_id", f"req-{idx}")),
                            principal_id=str(item["principal_id"]),
                            requested_lot_code=item.get("lot_code"),
                        )
                        for idx, item in enumerate(body["requests"])
                    ]
                    decisions = pipe.acl_gate.filter_batch(queries)
                    self._send_json(
                        HTTPStatus.OK,
                        {"decisions": [d.to_dict() for d in decisions]},
                    )
                    return
                decision = pipe.acl_gate.filter_for_principal(
                    principal_id=str(body["principal_id"]),
                    requested_lot_code=body.get("lot_code"),
                    request_id=str(body.get("request_id", "api-single")),
                )
                self._send_json(HTTPStatus.OK, decision.to_dict())
                return

            if route == "/api/v1/addendum/publish":
                replacements = tuple(
                    TenderClauseRecord(
                        clause_id=str(item["clause_id"]),
                        lot_code=str(item["lot_code"]).upper(),
                        security_level=str(item["security_level"]).upper(),
                        boq_code=str(item.get("boq_code", "")),
                        chapter_ref=str(item.get("chapter_ref", "")),
                        revision_no=int(item.get("revision_no", 2)),
                        effective_from=str(item["effective_from"]),
                        effective_until=item.get("effective_until"),
                        superseded_by=item.get("superseded_by"),
                        status=str(item.get("status", "ACTIVE")).upper(),
                        raw_text=str(item["raw_text"]),
                    )
                    for item in body.get("replacement_clauses", [])
                )
                req = AddendumPublishRequest(
                    addendum_id=str(body["addendum_id"]),
                    project_code=str(body.get("project_code", "GZ-METRO-L18-2026")),
                    lot_code=str(body["lot_code"]).upper(),
                    expected_edition_no=int(body["expected_edition_no"]),
                    effective_from=str(body["effective_from"]),
                    bid_opening_deadline=str(body["bid_opening_deadline"]),
                    supersedes_clause_ids=tuple(str(x) for x in body.get("supersedes_clause_ids", [])),
                    replacement_clauses=replacements,
                    notes=str(body.get("notes", "")),
                    allow_post_deadline_extension=bool(body.get("allow_post_deadline_extension", False)),
                    supersession_map={
                        str(new_id): str(old_id)
                        for new_id, old_id in (body.get("supersession_map") or {}).items()
                    },
                    overlap_resolution_mode=str(
                        body.get("overlap_resolution_mode", OVERLAP_MODE_REJECT_BATCH)
                    ),
                )
                receipt = pipe.timeline.publish_addendum(req)
                self._send_json(HTTPStatus.CREATED, receipt.to_dict())
                return

            if route == "/api/v1/policy/update":
                patch = body.get("policy_patch", {})
                if not isinstance(patch, dict):
                    raise ValueError("policy_patch 必须为对象")
                token = pipe.timeline.update_policy(patch)
                self._send_json(HTTPStatus.OK, token.to_dict())
                return

            if route == "/api/v1/qa/ask":
                result = pipe.ask(
                    principal_id=str(body["principal_id"]),
                    query=str(body.get("query", "")),
                    bid_opening_time=str(body["bid_opening_time"]),
                    lot_code=body.get("lot_code"),
                    history=body.get("history", []),
                    session_id=str(body.get("session_id", "SESS-HTTP")),
                    top_k=body.get("top_k"),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if route == "/api/v1/audit/export":
                filename = Path(str(body.get("filename", "audit_dossier.json"))).name
                lot = body.get("lot_code")
                receipt = pipe.journal.export_journal(self.server.export_dir / filename, lot_code=lot)
                self._send_json(HTTPStatus.OK, receipt.to_dict())
                return

        except RevisionConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "expected_edition": exc.expected_edition,
                    "actual_edition": exc.actual_edition,
                },
            )
            return
        except OverlapWindowConflictError as exc:
            self._send_json(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                {
                    "error": str(exc),
                    "conflict_kind": "COEXISTING_WINDOW_OVERLAP",
                    "resolution_mode": exc.resolution_hint,
                    "conflicts": [c.to_dict() for c in exc.conflicts],
                },
            )
            return
        except (TimelineWindowConflictError, SupersessionTraceabilityError) as exc:
            self._send_json(HTTPStatus.UNPROCESSABLE_ENTITY, {"error": str(exc)})
            return
        except (KeyError, ValueError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"参数错误: {exc}"})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"未找到路由: {route}"})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
    policy_path: str | Path | None = None,
    corpus_path: str | Path | None = None,
    export_dir: str | Path | None = None,
) -> TenderVaultHttpServer:
    root = default_project_root()
    actual_db = Path(db_path) if db_path else Path(tempfile.gettempdir()) / "tender_rag_vault.db"
    actual_policy = Path(policy_path) if policy_path else root / "configs/tender_rag_policy.json"
    actual_export = Path(export_dir) if export_dir else Path(tempfile.gettempdir()) / "tender_rag_exports"

    pipeline = TenderVaultPipeline(db_path=actual_db, policy_path=actual_policy)
    if corpus_path and Path(corpus_path).is_file():
        pipeline.seed_from_file(corpus_path)
    return TenderVaultHttpServer((host, port), pipeline=pipeline, export_dir=actual_export)


def main(argv: Sequence[str] | None = None) -> int:
    root = default_project_root()
    parser = argparse.ArgumentParser(description="招投标规范对话检索 HTTP 服务")
    parser.add_argument("--host", default=os.environ.get("TENDER_VAULT_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("TENDER_VAULT_PORT", "8000")))
    parser.add_argument(
        "--db",
        default=os.environ.get("TENDER_VAULT_DB_PATH", str(Path(tempfile.gettempdir()) / "tender_rag_vault.db")),
    )
    parser.add_argument(
        "--policy",
        default=os.environ.get("TENDER_VAULT_POLICY_PATH", str(root / "configs/tender_rag_policy.json")),
    )
    parser.add_argument(
        "--corpus",
        default=str(root / "sample_data/metro_bidding_corpus.json"),
    )
    parser.add_argument(
        "--export-dir",
        default=os.environ.get("TENDER_VAULT_EXPORT_DIR", str(Path(tempfile.gettempdir()) / "tender_rag_exports")),
    )
    args = parser.parse_args(argv)

    server = create_server(
        host=args.host,
        port=args.port,
        db_path=args.db,
        policy_path=args.policy,
        corpus_path=args.corpus,
        export_dir=args.export_dir,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
