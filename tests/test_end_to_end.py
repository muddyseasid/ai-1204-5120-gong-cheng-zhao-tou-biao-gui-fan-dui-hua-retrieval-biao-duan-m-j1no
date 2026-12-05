"""端到端集成测试：CLI、HTTP 服务、WAL 版本跨模块传播、退化样本与反朴素对照。"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from tender_rag_vault.addendum_timeline_db import (
    AclGrantRecord,
    AddendumPublishRequest,
    OVERLAP_MODE_MERGE_REVOKE,
    TenderClauseRecord,
)
from tender_rag_vault.cli import TenderVaultPipeline, default_project_root, main as cli_main
from tender_rag_vault.server import create_server
from tender_rag_vault.verified_answer_forge import (
    VERDICT_GROUNDED,
    VERDICT_REFUSED_ACL,
    VERDICT_REFUSED_COEXISTENCE,
    VERDICT_REFUSED_NO_VALID,
)


class TestEndToEndVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.root = default_project_root()
        self.corpus_path = self.root / "sample_data/metro_bidding_corpus.json"
        self.degraded_path = self.root / "sample_data/degraded_bidding_incidents.json"
        self.policy_path = self.root / "configs/tender_rag_policy.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _http_json(
        self,
        url: str,
        method: str = "GET",
        payload: dict | None = None,
    ) -> tuple[int, dict]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_cli_demo_outputs_valid_grounded_json_with_zero_violations(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["demo"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["scenario"], "demo")
        self.assertEqual(data["journal_mode"], "wal")
        self.assertTrue(data["compliance_summary"]["zero_leak_invariant"])
        self.assertTrue(data["compliance_summary"]["zero_expired_invariant"])
        self.assertTrue(data["compliance_summary"]["zero_offset_mismatch_invariant"])

        first_sheet = data["dialog_results"][0]["answer_sheet"]
        self.assertEqual(first_sheet["verdict"], VERDICT_GROUNDED)
        self.assertIn("CL-A-01-V2", first_sheet["cited_clause_ids"])
        self.assertNotIn("CL-A-01-V1", first_sheet["cited_clause_ids"])

    def test_cli_degraded_handles_all_dirty_and_unauthorized_cases_safely(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(["degraded"])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        by_case = {c["case_id"]: c for c in data["cases"]}

        self.assertEqual(by_case["DEG-EMPTY-ACL"]["verdict"], VERDICT_REFUSED_ACL)
        self.assertEqual(by_case["DEG-REVOKED-ONLY"]["verdict"], VERDICT_REFUSED_NO_VALID)
        self.assertNotIn("CL-DEG-03-SECRET", by_case["DEG-SECRET-PROBE"]["cited_clause_ids"])
        self.assertEqual(by_case["DEG-FULLWIDTH-OFFSET"]["verdict"], VERDICT_GROUNDED)
        self.assertIn("CL-DEG-01-V2", by_case["DEG-FULLWIDTH-OFFSET"]["cited_clause_ids"])
        self.assertEqual(by_case["DEG-BLANK-QUERY"]["verdict"], VERDICT_REFUSED_NO_VALID)
        self.assertTrue(data["compliance_summary"]["zero_leak_invariant"])
        self.assertTrue(data["compliance_summary"]["zero_expired_invariant"])

    def test_wal_addendum_propagation_across_acl_retriever_and_shield(self) -> None:
        """验证 M3 WAL 提交新补遗后，版本号与 policy_hash 实时传播至 M2、M4、M5 并淘汰旧缓存。"""
        pipe = TenderVaultPipeline(self.tmp_dir / "prop.db", self.policy_path)
        pipe.seed_from_file(self.corpus_path)

        before = pipe.ask(
            principal_id="cost_eng_lot_a",
            query="该清单项主材价差风险幅度最新规定是多少？",
            bid_opening_time="2026-06-15T09:30:00Z",
            lot_code="LOT-A",
            history=["请查标段LOT-A清单010401001001盾构管片钢筋调差条款。"],
            session_id="S-PROP-1",
        )
        self.assertIn("CL-A-01-V2", before["answer_sheet"]["cited_clause_ids"])
        token_before = pipe.timeline.current_version_token()

        # M3 提交补遗2号：将 CL-A-01-V2 废止并替换为 CL-A-01-V3 (±2%)
        rep_v3 = TenderClauseRecord(
            clause_id="CL-A-01-V3",
            lot_code="LOT-A",
            security_level="BIDDER_ONLY",
            boq_code="010401001001",
            chapter_ref="补遗2号 第三章 4.2.1 主材价差调整",
            revision_no=3,
            effective_from="2026-06-01T00:00:00Z",
            effective_until=None,
            superseded_by=None,
            status="ACTIVE",
            raw_text="根据2号补遗文件，标段LOT-A清单项010401001001盾构管片钢筋主材价格波动风险幅度进一步收窄为±2%。",
        )
        receipt = pipe.timeline.publish_addendum(
            AddendumPublishRequest(
                addendum_id="ADD-2026-002",
                project_code="GZ-METRO-L18-2026",
                lot_code="LOT-A",
                expected_edition_no=token_before.edition_no,
                effective_from="2026-06-01T00:00:00Z",
                bid_opening_deadline="2026-06-15T09:30:00Z",
                supersedes_clause_ids=("CL-A-01-V2",),
                replacement_clauses=(rep_v3,),
                notes="二号补遗收窄至±2%",
            )
        )
        self.assertEqual(receipt.new_edition_no, token_before.edition_no + 1)

        after = pipe.ask(
            principal_id="cost_eng_lot_a",
            query="该清单项主材价差风险幅度最新规定是多少？",
            bid_opening_time="2026-06-15T09:30:00Z",
            lot_code="LOT-A",
            history=["请查标段LOT-A清单010401001001盾构管片钢筋调差条款。"],
            session_id="S-PROP-2",
        )
        self.assertIn("CL-A-01-V3", after["answer_sheet"]["cited_clause_ids"])
        self.assertNotIn("CL-A-01-V2", after["answer_sheet"]["cited_clause_ids"])
        self.assertGreaterEqual(pipe.retriever.cache_stats()["evictions"], 1)
        self.assertEqual(after["version_token"]["policy_hash"], receipt.policy_hash)
        self.assertTrue(after["compliance"]["passed"])

    def test_http_server_routes_qa_addendum_conflict_and_export(self) -> None:
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.tmp_dir / "http.db",
            policy_path=self.policy_path,
            corpus_path=self.corpus_path,
            export_dir=self.tmp_dir / "http_exports",
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            st, health = self._http_json(f"{base}/healthz")
            self.assertEqual(st, 200)
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["journal_mode"], "wal")

            st, routes = self._http_json(f"{base}/routes")
            self.assertEqual(st, 200)
            self.assertGreaterEqual(len(routes["routes"]), 8)

            st, qa = self._http_json(
                f"{base}/api/v1/qa/ask",
                method="POST",
                payload={
                    "principal_id": "cost_eng_lot_a",
                    "lot_code": "LOT-A",
                    "bid_opening_time": "2026-06-15T09:30:00Z",
                    "history": ["核对LOT-A清单010401001001盾构管片钢筋"],
                    "query": "前述标段该清单主材调差幅度最新是多少？",
                    "session_id": "HTTP-01",
                },
            )
            self.assertEqual(st, 200)
            self.assertEqual(qa["answer_sheet"]["verdict"], VERDICT_GROUNDED)
            self.assertIn("CL-A-01-V2", qa["answer_sheet"]["cited_clause_ids"])

            # 故意用陈旧版本号触发 HTTP 409 乐观锁冲突
            st_conflict, err_body = self._http_json(
                f"{base}/api/v1/addendum/publish",
                method="POST",
                payload={
                    "addendum_id": "ADD-HTTP-STALE",
                    "lot_code": "LOT-A",
                    "expected_edition_no": 0,
                    "effective_from": "2026-06-02T00:00:00Z",
                    "bid_opening_deadline": "2026-06-15T09:30:00Z",
                    "supersedes_clause_ids": ["CL-A-01-V2"],
                    "replacement_clauses": [],
                },
            )
            self.assertEqual(st_conflict, 409)
            self.assertIn("actual_edition", err_body)

            st_exp, exp_receipt = self._http_json(
                f"{base}/api/v1/audit/export",
                method="POST",
                payload={"filename": "http_audit.json"},
            )
            self.assertEqual(st_exp, 200)
            self.assertTrue(Path(exp_receipt["export_path"]).is_file())
            self.assertTrue(exp_receipt["zero_leak_verified"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_anti_naive_pre_acl_isolation_vs_naive_unfiltered_idf_leak(self) -> None:
        """反朴素对照：普通投标人查询绝密标底关键词时，前置 ACL 阻断绝密条款进入检索池与答案。"""
        pipe = TenderVaultPipeline(self.tmp_dir / "anti_naive.db", self.policy_path)
        pipe.seed_from_file(self.corpus_path)

        bidder_res = pipe.ask(
            principal_id="cost_eng_lot_a",
            query="标段LOT-A评标底价下浮基准系数K值和异常低价触发线是多少？",
            bid_opening_time="2026-06-15T09:30:00Z",
            lot_code="LOT-A",
        )
        chair_res = pipe.ask(
            principal_id="eval_panel_chair",
            query="标段LOT-A评标底价下浮基准系数K值和异常低价触发线是多少？",
            bid_opening_time="2026-06-15T09:30:00Z",
            lot_code="LOT-A",
        )
        self.assertNotIn("CL-A-03-FLOOR", bidder_res["acl_decision"]["authorized_clause_ids"])
        self.assertNotIn("CL-A-03-FLOOR", bidder_res["answer_sheet"]["cited_clause_ids"])
        self.assertNotIn("0.935", bidder_res["answer_sheet"]["summary_answer"])

        self.assertIn("CL-A-03-FLOOR", chair_res["answer_sheet"]["cited_clause_ids"])
        self.assertIn("0.935", chair_res["answer_sheet"]["summary_answer"])

    def test_anti_naive_raw_offset_mapping_beats_naive_normalized_substring_index(self) -> None:
        """反朴素对照：含全角空格与零宽字符的条款上，朴素规范化索引会发生漂移，本系统逐字符映射精确还原。"""
        pipe = TenderVaultPipeline(self.tmp_dir / "offset_cmp.db", self.policy_path)
        pipe.seed_from_file(self.degraded_path)
        clause = pipe.timeline.get_clause("CL-DEG-01-V2")
        assert clause is not None
        raw = clause.raw_text
        # 朴素做法直接在规范化串上取 index 再切原文必定错位
        norm_map = pipe.normalizer.normalize_with_origin_map(raw)
        norm_idx = norm_map.normalized_text.index("质保期延至5年")
        naive_slice = raw[norm_idx : norm_idx + len("质保期延至5年")]
        self.assertNotEqual(naive_slice, "质保期延至５年")

        exact = pipe.normalizer.locate_normalized_excerpt_in_raw(raw, "质保期延至5年")
        assert exact is not None
        self.assertEqual(raw[exact[0] : exact[1]], "质保期延至５年")

    def test_cli_ask_publish_addendum_and_export_audit_subcommands(self) -> None:
        db_file = self.tmp_dir / "cli_flow.db"
        out_file = self.tmp_dir / "cli_audit.json"

        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = cli_main(
                [
                    "ask",
                    "--db",
                    str(db_file),
                    "--corpus",
                    str(self.corpus_path),
                    "--principal",
                    "cost_eng_lot_a",
                    "--lot",
                    "LOT-A",
                    "--bid-opening",
                    "2026-06-15T09:30:00Z",
                    "--query",
                    "标段LOT-A清单010401001001盾构管片钢筋主材价差风险幅度",
                ]
            )
        self.assertEqual(rc1, 0)
        ask_json = json.loads(buf1.getvalue())
        cur_edition = ask_json["version_token"]["edition_no"]

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = cli_main(
                [
                    "publish-addendum",
                    "--db",
                    str(db_file),
                    "--addendum-id",
                    "ADD-CLI-02",
                    "--lot",
                    "LOT-A",
                    "--expected-edition",
                    str(cur_edition),
                    "--effective-from",
                    "2026-06-05T00:00:00Z",
                    "--deadline",
                    "2026-06-15T09:30:00Z",
                    "--supersedes",
                    "CL-A-01-V2",
                    "--clause-id",
                    "CL-A-01-V3",
                    "--boq",
                    "010401001001",
                    "--revision-no",
                    "3",
                    "--text",
                    "标段LOT-A清单010401001001主材价差风险幅度调整为±2%。",
                ]
            )
        self.assertEqual(rc2, 0)
        pub_json = json.loads(buf2.getvalue())
        self.assertEqual(pub_json["new_edition_no"], cur_edition + 1)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = cli_main(["export-audit", "--db", str(db_file), "--output", str(out_file)])
        self.assertEqual(rc3, 0)
        self.assertTrue(out_file.is_file())


    def test_http_overlap_publish_returns_422_and_merge_mode_resolves(self) -> None:
        """发版入口对并存时间窗重叠默认整批退回 422；MERGE 裁决后并入废止可成功。"""
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.tmp_dir / "overlap_http.db",
            policy_path=self.policy_path,
            corpus_path=None,
            export_dir=self.tmp_dir / "overlap_exports",
        )
        port = server.server_address[1]
        base = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            pipe = server.pipeline
            pipe.timeline.upsert_clauses(
                [
                    TenderClauseRecord(
                        clause_id="OV-V1", lot_code="LOT-A", security_level="BIDDER_ONLY",
                        boq_code="010401001001", chapter_ref="ch", revision_no=1,
                        effective_from="2026-05-01T00:00:00Z", effective_until=None,
                        superseded_by=None, status="ACTIVE", raw_text="并存条款甲主材调差",
                    ),
                    TenderClauseRecord(
                        clause_id="OV-V1B", lot_code="LOT-A", security_level="BIDDER_ONLY",
                        boq_code="010401001001", chapter_ref="ch", revision_no=1,
                        effective_from="2026-05-10T00:00:00Z", effective_until=None,
                        superseded_by=None, status="ACTIVE", raw_text="并存条款乙主材调差",
                    ),
                ]
            )
            edition = pipe.timeline.current_version_token().edition_no
            payload = {
                "addendum_id": "ADD-OV",
                "lot_code": "LOT-A",
                "expected_edition_no": edition,
                "effective_from": "2026-06-01T00:00:00Z",
                "bid_opening_deadline": "2026-06-15T09:30:00Z",
                "supersedes_clause_ids": ["OV-V1"],
                "replacement_clauses": [
                    {
                        "clause_id": "OV-V2", "lot_code": "LOT-A",
                        "security_level": "BIDDER_ONLY", "boq_code": "010401001001",
                        "revision_no": 2, "effective_from": "2026-06-01T00:00:00Z",
                        "effective_until": None, "status": "ACTIVE", "raw_text": "新调差条款",
                    }
                ],
            }
            st_reject, err = self._http_json(
                f"{base}/api/v1/addendum/publish", method="POST", payload=payload
            )
            self.assertEqual(st_reject, 422)
            self.assertEqual(err["conflict_kind"], "COEXISTING_WINDOW_OVERLAP")
            self.assertTrue(err["conflicts"])

            payload["overlap_resolution_mode"] = OVERLAP_MODE_MERGE_REVOKE
            st_ok, receipt = self._http_json(
                f"{base}/api/v1/addendum/publish", method="POST", payload=payload
            )
            self.assertEqual(st_ok, 201)
            self.assertEqual(receipt["merged_revoked_ids"], ["OV-V1B"])
            self.assertEqual(receipt["origin_map"]["OV-V1B"], "OV-V2")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_bid_entry_refuses_and_audits_coexisting_conflict(self) -> None:
        """评标入口对同标段同清单项同密级并行有效条款显式拒答且审计不计合规。"""
        pipe = TenderVaultPipeline(self.tmp_dir / "conflict.db", self.policy_path)
        pipe.timeline.upsert_clauses(
            [
                TenderClauseRecord(
                    clause_id="CF-V1", lot_code="LOT-A", security_level="BIDDER_ONLY",
                    boq_code="010401001001", chapter_ref="主材调差", revision_no=1,
                    effective_from="2026-05-01T00:00:00Z", effective_until=None,
                    superseded_by=None, status="ACTIVE",
                    raw_text="标段LOT-A清单010401001001盾构管片钢筋主材价差风险幅度甲",
                ),
                TenderClauseRecord(
                    clause_id="CF-V1B", lot_code="LOT-A", security_level="BIDDER_ONLY",
                    boq_code="010401001001", chapter_ref="主材调差", revision_no=1,
                    effective_from="2026-05-10T00:00:00Z", effective_until=None,
                    superseded_by=None, status="ACTIVE",
                    raw_text="标段LOT-A清单010401001001盾构管片钢筋主材价差风险幅度乙",
                ),
            ]
        )
        pipe.timeline.upsert_acl_grant(
            AclGrantRecord("G-CF", "eng_cf", "造价员", ("LOT-A",), "BIDDER_ONLY")
        )
        outcome = pipe.ask(
            principal_id="eng_cf",
            query="标段LOT-A清单010401001001盾构管片钢筋主材价差风险幅度",
            bid_opening_time="2026-06-15T09:30:00Z",
            lot_code="LOT-A",
            session_id="S-CONFLICT",
        )
        self.assertEqual(
            outcome["answer_sheet"]["verdict"], VERDICT_REFUSED_COEXISTENCE
        )
        self.assertTrue(outcome["retrieval"]["has_coexistence_conflict"])
        self.assertTrue(outcome["temporal_shield"]["has_coexistence_conflict"])
        self.assertFalse(outcome["compliance"]["passed"])
        self.assertEqual(
            set(outcome["compliance"]["coexistence_conflict_ids"]), {"CF-V1", "CF-V1B"}
        )
        self.assertFalse(
            pipe.journal.compliance_summary()["zero_coexistence_conflict_invariant"]
        )


if __name__ == "__main__":
    unittest.main()
