"""采样课程演练封卷/解封链的单元测试。

覆盖任务书点名的规则：同一登记、真实回放取证、600us 连续无打断、同窗口、
打断反例、窗口尾端反例、长服务重复导入/多回执去重、两次分别开始分别计、
课前预留不可挪用与占用审计、现场加类修正案、换班登记核对、回单复核与
篡改发现、CLI 退出码。
"""
import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest

from fwstack.drill import (
    CODE_REGISTRATION,
    evaluate_bundle,
    main as drill_main,
    run_course,
    verify_receipt,
)
from fwstack.deliver import fingerprint

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COURSE_DIR = os.path.join(ROOT, "examples", "course")
BUNDLES = os.path.join(COURSE_DIR, "bundles")
SOURCES = os.path.join(COURSE_DIR, "sources")


def bundle_dir(name: str) -> str:
    return os.path.join(BUNDLES, name)


def run_in_tmp(name: str) -> tuple[dict, str]:
    out = tempfile.mkdtemp(prefix=f"drill-test-{name}-")
    report = run_course(bundle_dir(name), out_dir=out)
    return report, out


def load_manifest(name: str) -> dict:
    with open(os.path.join(bundle_dir(name), "course.json"), encoding="utf-8") as fh:
        return json.load(fh)


class StandardCourseTests(unittest.TestCase):
    def test_standard_unseals_two_independent_600us_services(self):
        report, out = run_in_tmp("standard")
        self.assertEqual(report["exit_code"], 0)
        v = report["evaluation"].verdict
        self.assertTrue(v["unsealed"], v["blockers"])
        cr = report["evaluation"].category_results["low"]
        self.assertEqual(cr["need"], 2)
        self.assertEqual(cr["legal_independent_samples"], 2)
        self.assertEqual(cr["selected_service_keys"],
                         ["main_two_low#0", "main_two_low#1"])
        seal = report["seal"]
        self.assertEqual(seal["schema"], "fwstack/drill-seal/v1")
        registry = seal["used_sample_registry"]
        self.assertEqual(len(registry), 2)
        for entry in registry:
            self.assertEqual(entry["longest_continuous_us"], 600)
            self.assertEqual(entry["interruptions"], [])
            self.assertTrue(entry["started_us"] >= 0 and entry["finished_us"] <= 1500)
        # 回单存在且可从回单重新回放核对同一证明
        self.assertTrue(os.path.isfile(report["paths"]["receipt"]))
        chk = verify_receipt(report["paths"]["receipt"], bundle_dir=bundle_dir("standard"))
        self.assertTrue(chk["ok"], chk["problems"])
        self.assertIn("replay:main_two_low", chk["checked"])
        shutil.rmtree(out, ignore_errors=True)

    def test_receipt_tamper_is_detected_by_rerun(self):
        report, out = run_in_tmp("standard")
        receipt_path = report["paths"]["receipt"]
        rp = os.path.join(out, "receipt_copy.json")
        shutil.copy(receipt_path, rp)
        with open(rp, encoding="utf-8") as fh:
            receipt = json.load(fh)
        receipt["used_sample_registry"][0]["finished_us"] = 9999
        # 伪造者重算回单自身摘要，仍应被“重新回放”戳穿
        from fwstack.drill import digest_obj
        receipt["receipt_digest"] = digest_obj(
            {k: v for k, v in receipt.items() if k != "receipt_digest"})
        with open(rp, "w", encoding="utf-8") as fh:
            json.dump(receipt, fh, ensure_ascii=False)
        chk = verify_receipt(rp, bundle_dir=bundle_dir("standard"))
        self.assertFalse(chk["ok"])
        self.assertTrue(any("重放为 800" in p for p in chk["problems"]), chk["problems"])
        shutil.rmtree(out, ignore_errors=True)


class NegativeMutationTests(unittest.TestCase):
    def test_interrupted_sample_leaves_only_one_legal(self):
        report, out = run_in_tmp("interrupted")
        self.assertEqual(report["exit_code"], 2)
        v = report["evaluation"].verdict
        self.assertFalse(v["unsealed"])
        cr = report["evaluation"].category_results["low"]
        self.assertEqual(cr["legal_independent_samples"], 1)
        bad = next(s for s in report["evaluation"].samples
                   if s.service.service_key == "main_broken#1")
        self.assertEqual(len(bad.service.interruptions), 1)
        intr = bad.service.interruptions[0]
        self.assertEqual((intr.level, intr.started, intr.finished), ("high", 900, 1100))
        self.assertEqual(bad.service.longest_continuous_us, 500)
        reasons = bad.qualification["low"]["reasons"]
        self.assertTrue(any("SERVICE_INTERRUPTED:by=high" in r for r in reasons))
        self.assertTrue(any("CONTINUOUS_SEGMENT_TOO_SHORT:longest=500" in r for r in reasons))
        good = next(s for s in report["evaluation"].samples
                    if s.service.service_key == "main_broken#0")
        self.assertTrue(good.qualification["low"]["legal"])
        # 阻断时不发教学包/回单
        self.assertIsNone(report["paths"]["receipt"])
        self.assertFalse(os.path.exists(os.path.join(out, "receipt.json")))
        self.assertTrue(os.path.isfile(os.path.join(out, "sealed_roll.json")))
        shutil.rmtree(out, ignore_errors=True)

    def test_window_tail_before_second_completion_blocks(self):
        report, out = run_in_tmp("window_tail")
        self.assertFalse(report["evaluation"].verdict["unsealed"])
        cr = report["evaluation"].category_results["low"]
        self.assertEqual(cr["legal_independent_samples"], 1)
        s2 = next(s for s in report["evaluation"].samples
                  if s.service.service_key == "main_two_low#1")
        self.assertTrue(any("WINDOW_OUT_OF_RANGE:finished=1400>end=1300" in r
                             for r in s2.qualification["low"]["reasons"]))
        s1 = next(s for s in report["evaluation"].samples
                  if s.service.service_key == "main_two_low#0")
        self.assertTrue(s1.qualification["low"]["legal"])
        shutil.rmtree(out, ignore_errors=True)

    def test_one_long_service_imported_twice_counts_once(self):
        report, out = run_in_tmp("duplicate")
        v = report["evaluation"].verdict
        self.assertFalse(v["unsealed"])
        cr = report["evaluation"].category_results["low"]
        self.assertEqual(cr["legal_independent_samples"], 1)
        groups = [d for d in v["duplicate_groups"]
                  if d["kind"] == "duplicate_slip_import"]
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["slip_ids"], ["SLIP-D1", "SLIP-D2"])
        merged = [s for s in report["evaluation"].samples
                  if s.service.service_key == "long_one#0"]
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].slip_ids, ["SLIP-D1", "SLIP-D2"])
        self.assertIn("DUPLICATE_SOURCE_SERVICE", v["finding_codes"])
        shutil.rmtree(out, ignore_errors=True)


class ReservationTests(unittest.TestCase):
    def test_reserved_slot_occupied_by_high_is_audited_and_blocks(self):
        report, out = run_in_tmp("reserved_occupied")
        v = report["evaluation"].verdict
        self.assertFalse(v["unsealed"])
        audits = {a["reservation_id"]: a for a in report["evaluation"].reservation_audit}
        self.assertTrue(audits["RES-LOW-1"]["fulfilled"])
        self.assertEqual(audits["RES-LOW-1"]["sample_id"],
                         next(s.sample_id for s in report["evaluation"].samples
                              if s.service.service_key == "res_clean#0"))
        lost = audits["RES-LOW-2"]
        self.assertFalse(lost["fulfilled"])
        self.assertTrue(any("SERVICE_INTERRUPTED:by=high" in r for r in lost["reasons"]))
        self.assertTrue(lost["non_transferable"])
        self.assertIn("RESERVED_BEAT_LOST", v["finding_codes"])
        self.assertEqual(
            report["evaluation"].category_results["low"]["legal_independent_samples"], 1)
        shutil.rmtree(out, ignore_errors=True)

    def test_on_duty_samples_verified_separately_recover_course(self):
        report, out = run_in_tmp("reserved_recovered")
        self.assertTrue(report["evaluation"].verdict["unsealed"],
                        report["evaluation"].verdict["blockers"])
        keys = report["evaluation"].category_results["low"]["selected_service_keys"]
        self.assertEqual(keys, ["on_duty_clean#0", "res_clean#0"])
        audits = {a["reservation_id"]: a["fulfilled"]
                  for a in report["evaluation"].reservation_audit}
        self.assertEqual(audits, {"RES-LOW-1": True, "RES-LOW-2": False})
        chk = verify_receipt(report["paths"]["receipt"],
                             bundle_dir=bundle_dir("reserved_recovered"))
        self.assertTrue(chk["ok"], chk["problems"])
        shutil.rmtree(out, ignore_errors=True)

    def test_authorized_supplementary_run_remedies_shortfall(self):
        report, out = run_in_tmp("reserved_remedied")
        self.assertTrue(report["evaluation"].verdict["unsealed"],
                        report["evaluation"].verdict["blockers"])
        keys = report["evaluation"].category_results["low"]["selected_service_keys"]
        self.assertIn("supp_clean#0", keys)
        self.assertIn("res_clean#0", keys)
        ext = report["evaluation"].extension_audit[0]
        self.assertEqual(ext["id"], "EXT-SUPP-1")
        self.assertTrue(ext["signature_ok"])
        self.assertEqual(ext["run_authorizations"]["supp_clean"],
                         {"extension": "EXT-SUPP-1"})
        shutil.rmtree(out, ignore_errors=True)


class AddedCategoryTests(unittest.TestCase):
    def test_on_site_category_addition_is_enforced_against_this_round(self):
        report, out = run_in_tmp("added_category")
        self.assertTrue(report["evaluation"].verdict["unsealed"],
                        report["evaluation"].verdict["blockers"])
        results = report["evaluation"].category_results
        self.assertEqual(results["low"]["legal_independent_samples"], 2)
        self.assertEqual(results["high"]["need"], 1)
        self.assertEqual(results["high"]["selected_service_keys"], ["high_main#0"])
        hi = next(s for s in report["evaluation"].samples
                  if s.service.service_key == "high_main#0")
        self.assertEqual(hi.service.longest_continuous_us, 200)
        self.assertEqual(hi.service.interruptions, [])
        chain = report["evaluation"].requirement_chain
        self.assertEqual(chain[0]["id"], "AM-ADD-HIGH-1")
        self.assertTrue(chain[0]["signature_ok"])
        chk = verify_receipt(report["paths"]["receipt"],
                             bundle_dir=bundle_dir("added_category"))
        self.assertTrue(chk["ok"], chk["problems"])
        shutil.rmtree(out, ignore_errors=True)

    def test_added_category_without_evidence_blocks_old_low_cannot_backfill(self):
        report, out = run_in_tmp("added_category_missing")
        v = report["evaluation"].verdict
        self.assertFalse(v["unsealed"])
        self.assertEqual(
            report["evaluation"].category_results["high"]["shortfall"], 1)
        self.assertEqual(
            report["evaluation"].category_results["low"]["legal_independent_samples"], 2)
        shutil.rmtree(out, ignore_errors=True)


class RegistrationShiftTests(unittest.TestCase):
    def test_same_registration_after_shift_change_reuses_old_samples(self):
        report, out = run_in_tmp("shift_same")
        ev = report["evaluation"]
        self.assertTrue(ev.verdict["unsealed"], ev.verdict["blockers"])
        self.assertEqual(
            ev.category_results["low"]["selected_service_keys"],
            ["old_a#0", "old_b#0"])
        for s in ev.samples:
            self.assertEqual(s.registration_id, ev.course_reg.identity())
        chk = verify_receipt(report["paths"]["receipt"],
                             bundle_dir=bundle_dir("shift_same"))
        self.assertTrue(chk["ok"], chk["problems"])
        shutil.rmtree(out, ignore_errors=True)

    def test_changed_board_registration_rejects_old_verified_samples(self):
        report, out = run_in_tmp("shift_changed")
        ev = report["evaluation"]
        self.assertFalse(ev.verdict["unsealed"])
        old = [s for s in ev.samples if s.run_id in ("old_a", "old_b")]
        self.assertEqual(len(old), 2)
        # 旧样本的回放本身真实、完整、达 600us —— 问题只在登记不一致
        for s in old:
            self.assertTrue(s.service.completed)
            self.assertEqual(s.service.longest_continuous_us, 600)
            self.assertNotEqual(s.registration_id, ev.course_reg.identity())
            reasons = s.qualification["low"]["reasons"]
            self.assertTrue(any(CODE_REGISTRATION in r for r in reasons), reasons)
        with open(os.path.join(SOURCES, "course_board_shift2.fwboard"),
                  encoding="utf-8") as fh:
            fp_new = fingerprint(fh.read())
        self.assertEqual(ev.course_reg.board_fingerprint, fp_new)
        self.assertIn("front_desk_io", ev.course_reg.board_components)
        self.assertIsNone(report["paths"]["receipt"])
        shutil.rmtree(out, ignore_errors=True)

    def test_rerun_under_new_registration_unseals(self):
        report, out = run_in_tmp("shift_recovered")
        ev = report["evaluation"]
        self.assertTrue(ev.verdict["unsealed"], ev.verdict["blockers"])
        self.assertEqual(
            ev.category_results["low"]["selected_service_keys"],
            ["new_a#0", "new_b#0"])
        for s in ev.samples:
            self.assertEqual(s.registration_id, ev.course_reg.identity())
        shutil.rmtree(out, ignore_errors=True)


class SyntheticContractTests(unittest.TestCase):
    """用临时目录构造清单，验证去重/独立性/拒证等契约细节。"""

    def _write_config(self, tmp: str, *, board_path="examples/course/sources/course_board.fwboard",
                      prog_path="examples/course/sources/course_sampler.fw",
                      fp_mismatch=False) -> str:
        with open(os.path.join(BUNDLES, "standard", "config", "course.json"),
                  encoding="utf-8") as fh:
            cfg = json.load(fh)
        cfg["program"]["path"] = prog_path
        cfg["board"]["path"] = board_path
        if fp_mismatch:
            cfg["program"]["fingerprint"] = "0" * 16
        path = os.path.join(tmp, "cfg.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False)
        return "cfg.json"

    def _manifest(self, tmp: str, runs: list[dict], slips: list[dict],
                  categories=None, requirements=None, cfg_kwargs=None) -> dict:
        cfg_ref = self._write_config(tmp, **(cfg_kwargs or {}))
        return {
            "schema": "fwstack/drill-course/v1",
            "course_id": "SYNTH",
            "segment_id": "SYNTH-SEG",
            "registration": {
                "task_id": "t", "task_name": "合成课", "board_name": "COURSE_NANO",
                "board_components": ["sim_mcu"], "config": cfg_ref, "mode": "DRILL",
            },
            "requirements": requirements or {
                "signed_by": "实验长·测试", "signed_at": "2026-12-01T09:00:00+08:00",
                "window": {"start_us": 0, "end_us": 2000},
                "categories": categories or [{
                    "category": "low", "need": 2, "level": "low",
                    "min_continuous_us": 600, "require_uninterrupted": True,
                }],
            },
            "runs": runs,
            "slips": slips,
        }

    def test_split_receipts_of_one_long_service_count_as_one(self):
        tmp = tempfile.mkdtemp(prefix="drill-synth-")
        try:
            one_low = [{"at": 50, "level": "low"}]
            manifest = self._manifest(tmp,
                runs=[
                    {"run_id": "long", "config": "cfg.json", "events": one_low, "mode": "DRILL"},
                    {"run_id": "other", "config": "cfg.json", "events": one_low, "mode": "DRILL"},
                ],
                slips=[
                    {"slip_id": "S1", "category": "low", "run_id": "long",
                     "service": {"seq": 0},
                     "receipts": [{"receipt_id": "R1"}, {"receipt_id": "R2"}]},
                    {"slip_id": "S2", "category": "low", "run_id": "other",
                     "service": {"seq": 0}},
                ])
            ev = evaluate_bundle(manifest, tmp)
            # long 的两个回执合并为同一个样本
            long_samples = [s for s in ev.samples if s.run_id == "long"]
            self.assertEqual(len(long_samples), 1)
            self.assertEqual(long_samples[0].receipt_ids, ["R1", "R2"])
            self.assertEqual(long_samples[0].claim_count, 2)
            self.assertTrue(ev.verdict["unsealed"], ev.verdict["blockers"])
            self.assertEqual(
                ev.category_results["low"]["selected_service_keys"],
                ["long#0", "other#0"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_two_separate_starts_same_payload_count_separately(self):
        tmp = tempfile.mkdtemp(prefix="drill-synth-")
        try:
            payload = [{"at": 50, "level": "low"}]
            manifest = self._manifest(tmp,
                runs=[
                    {"run_id": "run_a", "config": "cfg.json", "events": payload, "mode": "DRILL"},
                    {"run_id": "run_b", "config": "cfg.json", "events": payload, "mode": "DRILL"},
                ],
                slips=[
                    {"slip_id": "A", "category": "low", "run_id": "run_a", "service": {"seq": 0}},
                    {"slip_id": "B", "category": "low", "run_id": "run_b", "service": {"seq": 0}},
                ])
            ev = evaluate_bundle(manifest, tmp)
            self.assertTrue(ev.verdict["unsealed"], ev.verdict["blockers"])
            self.assertEqual(
                ev.category_results["low"]["selected_service_keys"],
                ["run_a#0", "run_b#0"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_unresolvable_slip_is_hard_blocker(self):
        tmp = tempfile.mkdtemp(prefix="drill-synth-")
        try:
            manifest = self._manifest(tmp,
                runs=[{"run_id": "r", "config": "cfg.json",
                       "events": [{"at": 50, "level": "low"}], "mode": "DRILL"}],
                slips=[{"slip_id": "GHOST", "category": "low", "run_id": "r",
                        "service": {"seq": 42}}])
            ev = evaluate_bundle(manifest, tmp)
            self.assertFalse(ev.verdict["unsealed"])
            self.assertTrue(any(b["code"] == "REPLAY_UNAVAILABLE" for b in ev.verdict["blockers"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_fingerprint_replaced_source_rejects_replay(self):
        tmp = tempfile.mkdtemp(prefix="drill-synth-")
        try:
            # 配置指纹仍是 course_sampler，但把程序路径换成另一份源且指纹不改：
            # 等价于“先验演示被现场更换”，回放必须在指纹核验处被拒。
            manifest = self._manifest(tmp,
                runs=[{"run_id": "r", "config": "cfg.json",
                       "events": [{"at": 100, "level": "high"}], "mode": "DRILL"}],
                slips=[{"slip_id": "S", "category": "high", "run_id": "r",
                        "service": {"seq": 0}}],
                categories=[{"category": "high", "need": 1, "level": "high",
                             "min_continuous_us": 0, "require_uninterrupted": False}],
                cfg_kwargs={"prog_path": "examples/programs/sampler_late.fw"})
            ev = evaluate_bundle(manifest, tmp)
            self.assertFalse(ev.verdict["unsealed"])
            self.assertTrue(any("指纹失配" in b["detail"] or "回放被拒绝" in b["detail"]
                                for b in ev.verdict["blockers"]),
                            ev.verdict["blockers"])
            run = ev.runs["r"]
            self.assertIsNotNone(run.error)
            self.assertIn("指纹失配", run.error)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_bad_requirement_signature_is_blocker(self):
        manifest = {
            "schema": "fwstack/drill-course/v1",
            "course_id": "SYNTH",
            "registration": {},
            "requirements": {
                "signed_by": "实验长·测试",
                "window": {"start_us": 0, "end_us": 100},
                "categories": [{"category": "low", "need": 1, "level": "low"}],
                "signature": "SIG-deadbeefdeadbeefdeadbeef",
            },
            "runs": [],
            "slips": [],
        }
        ev = evaluate_bundle(manifest, tempfile.gettempdir())
        self.assertFalse(ev.verdict["unsealed"])
        self.assertTrue(any(b["code"] == "REQUIREMENT_SIGNATURE_INVALID"
                           for b in ev.verdict["blockers"]))


class CliTests(unittest.TestCase):
    def test_cli_run_exit_codes(self):
        out_ok = tempfile.mkdtemp(prefix="drill-cli-ok-")
        out_bad = tempfile.mkdtemp(prefix="drill-cli-bad-")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_ok = drill_main(["run", bundle_dir("standard"), "--out", out_ok])
            rc_bad = drill_main(["run", bundle_dir("duplicate"), "--out", out_bad])
        self.assertEqual(rc_ok, 0, buf.getvalue()[-2000:])
        self.assertEqual(rc_bad, 2)
        self.assertTrue(os.path.isfile(os.path.join(out_ok, "receipt.json")))
        self.assertFalse(os.path.exists(os.path.join(out_bad, "receipt.json")))
        shutil.rmtree(out_ok, ignore_errors=True)
        shutil.rmtree(out_bad, ignore_errors=True)

    def test_cli_verify_receipt(self):
        report, out = run_in_tmp("standard")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = drill_main(["verify-receipt", report["paths"]["receipt"],
                             "--bundle-dir", bundle_dir("standard")])
        self.assertEqual(rc, 0, buf.getvalue())
        shutil.rmtree(out, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
