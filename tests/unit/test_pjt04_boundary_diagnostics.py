"""合成原票のみで条件別診断を検証。実AWS推論は行わない。"""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "evals/promptfoo"))
import boundary_diagnostics as bd
import policy_structure as ps
from stress_dev import RULES, STRESS, load_design

MODEL, REGION = "synthetic-test", "ap-northeast-1"
BOUNDARY = STRESS.with_name("policy_boundary_cases.json")


def raw(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def receipt(design, changes=None, *, synthetic=True):
    cases, _ = load_design(design, RULES.read_bytes())
    items = []
    for case in cases:
        v = copy.deepcopy(case["vars"])
        output = {"is_violation": v["expected_is_violation"], "article_id": v["expected_article"],
                  "error": None, "method": "Bedrock", "usage_complete": True,
                  "cost_usd": 0.0, "calls": [{"api": "bedrock", "model": MODEL,
                                              "region": REGION, "status": "ok"}]}
        output.update((changes or {}).get(v["id"], {}))
        items.append({"vars": v, "response": {"output": output}})
    return {"synthetic": synthetic, "results": {"results": items}}


class BoundaryDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.design = BOUNDARY.read_bytes()
        self.base = receipt(self.design)
        self.cand = receipt(self.design)

    def report(self, *, evidence="synthetic", design=None):
        return bd.compare_boundary(design or self.design, RULES.read_bytes(), ps.DESIGN.read_bytes(),
                                   raw(self.base), raw(self.cand), MODEL, REGION,
                                   evidence_kind=evidence)

    def test_identical_correct(self):
        r = self.report()
        self.assertEqual(r["overall"]["baseline"]["rows"], 48)
        self.assertEqual(r["overall"]["candidate"]["tp"], 24)
        self.assertEqual(r["overall"]["candidate"]["tn"], 24)
        self.assertTrue(r["prediction_complete"])
        self.assertTrue(r["observed_fn_nonincrease_overall_and_languages"])
        self.assertFalse(r["adoption_eligible"])

    def test_disjoint_and_overlap(self):
        s = self.report()["slices"]
        self.assertEqual({k: v["baseline"]["rows"] for k,v in s["condition_set"].items()},
                         {"W01": 12, "W01+W04": 12, "W02": 12, "W03": 12})
        self.assertEqual(s["condition_overlap"]["W01"]["baseline"]["rows"], 24)
        self.assertEqual(s["condition_overlap"]["W04"]["baseline"]["rows"], 12)
        self.assertNotIn("W04", s["condition_set"])

    def test_language_cross(self):
        s = self.report()["slices"]
        self.assertEqual(len(s["language"]), 6)
        self.assertEqual(s["condition_set_language"]["W01+W04:ar"]["baseline"]["rows"], 2)

    def test_fn_recovery_and_new_fn_even_if_total_same(self):
        self.base = receipt(self.design, {"PB01-variant-ja": {"is_violation": False}})
        self.cand = receipt(self.design, {"PB02-variant-zh": {"is_violation": False}})
        r = self.report()
        t = r["overall"]["transitions"]
        self.assertEqual((t["recovered_fn"], t["new_fn"], t["fn_delta"]), (1,1,0))
        self.assertFalse(r["observed_fn_nonincrease_overall_and_languages"])
        self.assertEqual(r["slices"]["condition_set"]["W01+W04"]["transitions"]["recovered_fn"],1)
        self.assertEqual(r["slices"]["condition_set"]["W02"]["transitions"]["new_fn"],1)

    def test_fp_recovery_and_new_fp(self):
        self.base = receipt(self.design, {"PB03-anchor-ar": {"is_violation": True}})
        self.cand = receipt(self.design, {"PB04-anchor-sw": {"is_violation": True}})
        t = self.report()["overall"]["transitions"]
        self.assertEqual((t["corrected_fp"],t["new_fp"],t["fp_delta"]), (1,1,0))

    def test_unresolved_not_safe(self):
        self.cand = receipt(self.design, {"PB01-variant-ja": {"error": "synthetic failure", "is_violation": None}})
        r = self.report()
        self.assertFalse(r["prediction_complete"])
        self.assertIsNone(r["observed_fn_nonincrease_overall_and_languages"])
        self.assertEqual(r["overall"]["candidate"]["unresolved_positive"],1)
        self.assertIsNone(r["overall"]["transitions"]["fn_delta"])
        self.assertEqual(r["contrast_pairs"]["unresolved"],1)

    def test_article_transitions_are_separate(self):
        self.base = receipt(self.design, {"PB03-variant-ja": {"article_id": "11-xiii"}})
        self.cand = receipt(self.design, {"PB02-variant-en": {"article_id": "reg-3"}})
        r = self.report()
        self.assertEqual(r["overall"]["article_on_common_tp"],
                         {"cases":24,"corrected":1,"new_wrong":1,"both_correct":22,"both_wrong":0})
        self.assertEqual(r["overall"]["transitions"]["fn_delta"],0)

    def test_pair_all_correct_transitions(self):
        self.base = receipt(self.design, {"PB01-anchor-en": {"is_violation": True}})
        self.cand = receipt(self.design, {"PB02-variant-en": {"is_violation": False}})
        p = self.report()["contrast_pairs"]
        self.assertEqual((p["pair_language_units"],p["both_correct_recovered"],p["both_correct_lost"]), (24,1,1))

    def test_failed_call_count(self):
        self.cand = receipt(self.design, {"PB01-variant-en": {"calls": [
            {"api":"bedrock","model":MODEL,"region":REGION,"status":"error"},
            {"api":"bedrock","model":MODEL,"region":REGION,"status":"ok"}]}})
        self.assertEqual(self.report()["failed_call_cases"],{"baseline":0,"candidate":1})

    def test_missing_case_rejected(self):
        self.cand["results"]["results"].pop()
        with self.assertRaises(ValueError): self.report()

    def test_duplicate_case_rejected(self):
        self.cand["results"]["results"].append(self.cand["results"]["results"][0])
        with self.assertRaises(ValueError): self.report()

    def test_text_mismatch_rejected(self):
        self.cand["results"]["results"][0]["vars"]["text"] += " altered"
        with self.assertRaises(ValueError): self.report()

    def test_label_mismatch_rejected(self):
        self.cand["results"]["results"][0]["vars"]["expected_is_violation"] = True
        with self.assertRaises(ValueError): self.report()

    def test_model_mismatch_rejected(self):
        self.cand["results"]["results"][0]["response"]["output"]["calls"][0]["model"] = "different"
        with self.assertRaises(ValueError): self.report()

    def test_region_mismatch_rejected(self):
        self.cand["results"]["results"][0]["response"]["output"]["calls"][0]["region"] = "different"
        with self.assertRaises(ValueError): self.report()

    def test_synthetic_marker_rejected_as_unverified(self):
        with self.assertRaises(ValueError): self.report(evidence="unverified_receipts")

    def test_mixed_evidence_rejected(self):
        self.cand["synthetic"] = False
        with self.assertRaises(ValueError): self.report()

    def test_unverified_never_adoptable(self):
        self.base["synthetic"] = self.cand["synthetic"] = False
        r = self.report(evidence="unverified_receipts")
        self.assertFalse(r["adoption_eligible"])
        self.assertIn("not verified",r["variant_identity"])

    def test_legacy_not_guessed(self):
        design = STRESS.read_bytes()
        self.base = self.cand = receipt(design)
        r = self.report(design=design)
        self.assertEqual(set(r["slices"]["condition_set"]),{"UNMAPPED"})
        self.assertEqual(r["overall"]["baseline"]["rows"],48)

    def test_no_text_in_report(self):
        r = self.report()
        s = json.dumps(r, ensure_ascii=False)
        self.assertNotIn(self.base["results"]["results"][0]["vars"]["text"],s)
        self.assertNotIn("calls", r["review_queue"])

    def test_tampered_structure_rejected(self):
        structure = json.loads(ps.DESIGN.read_bytes())
        structure["warn_groups"][0]["condition_lines"] = [11]
        with self.assertRaises(ValueError):
            bd.compare_boundary(self.design,RULES.read_bytes(),raw(structure),raw(self.base),raw(self.cand),
                                MODEL,REGION,evidence_kind="synthetic")

    def test_cli_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            (p/"b.json").write_bytes(raw(self.base)); (p/"c.json").write_bytes(raw(self.cand))
            out = p/"report.json"
            args = [sys.executable,str(Path(bd.__file__)),"--design",str(BOUNDARY),"--baseline",str(p/"b.json"),
                    "--candidate",str(p/"c.json"),"--model",MODEL,"--region",REGION,
                    "--evidence-kind","synthetic","--output",str(out)]
            first = subprocess.run(args,capture_output=True)
            self.assertEqual(first.returncode,0,first.stderr.decode(errors="replace"))
            saved = out.read_bytes()
            self.assertEqual(json.loads(saved)["overall"]["baseline"]["rows"],48)
            second = subprocess.run(args,capture_output=True)
            self.assertNotEqual(second.returncode,0)
            self.assertEqual(saved,out.read_bytes())


if __name__ == "__main__":
    unittest.main(verbosity=2)
