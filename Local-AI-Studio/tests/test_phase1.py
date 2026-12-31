"""Phase 1 acceptance tests with local fakes. No live bridge or inference."""
from io import BytesIO
from pathlib import Path
import threading
import unittest
from unittest.mock import Mock, patch

from test_regression import Document, T, SOURCE, bridge, draw, engine, jobs, openbot, score, sw
from judge import evaluate_candidate
from ranking import Candidate
from validation import Budget, differences, is_assignment_protected_block, mask, restore

SAFE = {"assignment_safe": True}
OTHER = "The committee did not approve additional spending on the public library until the budget was reviewed in detail."
EDIT = OTHER.replace("additional", "extra")
FIRST = "humanizer-12b"
SECOND = sw.models.SMAUG


class Judge(unittest.TestCase):
    def test_paraphrase_drift_and_length(self):
        a = "The study found that regular exercise reduced stress among college students."
        b = "Regular exercise lowered stress in college students, according to the study."
        result = evaluate_candidate(a, b)
        self.assertEqual(result, evaluate_candidate(a, b))
        self.assertTrue(.60 <= result["meaning_score"] <= .92)
        self.assertEqual(result["verdict"], "approve")
        for bad in ("The study found", "Roses grow in sandy soil near rivers.", ""):
            self.assertIn("meaning_drift", evaluate_candidate(a, bad)["reasons"])
        self.assertEqual(evaluate_candidate(a, b, dict(min_meaning_score=.95))["verdict"], "reject")

    def test_negators_and_synonyms(self):
        for phrase in ("not", "never", "cannot", "didn't", "doesn’t", "without", "neither",
                       "no longer", "fails to", "lack of"):
            for a, b in [(phrase, ""), ("", phrase)]:
                result = evaluate_candidate(f"We {a} support this change.", f"We {b} support this change.", SAFE)
                self.assertFalse(result["polarity_ok"], phrase)
                self.assertIn("polarity_flip", result["reasons"])
        self.assertTrue(evaluate_candidate("It was not good.", "It was poor.", SAFE)["polarity_ok"])
        self.assertFalse(evaluate_candidate("It was not good.", "It was good.", SAFE)["polarity_ok"])

    def test_academic_entities(self):
        names = ["Keynesian", "Brown v. Board", "DSM-5", "GDP", "NATO", "RNA", "APA", "MLA",
                 "Table 2", "Fig. 1", "Equation 3"]
        a = "The report mentions " + ", ".join(names) + "."
        self.assertEqual(evaluate_candidate(a, a)["entity_retention"], 1)
        self.assertEqual(evaluate_candidate(a, "", SAFE)["missing_entities"], names)
        self.assertEqual(evaluate_candidate(a, a.replace("NATO", ""))["verdict"], "warn")
        self.assertIn("missing_entities", evaluate_candidate(a, a.replace("NATO", ""), SAFE)["reasons"])

    def test_tells(self):
        a = "It is worth noting the pivotal role of the intricate tapestry."
        self.assertEqual(evaluate_candidate(a, a)["verdict"], "warn")
        b = "Not only one but also two — not only today but also tomorrow — are possible."
        self.assertGreaterEqual(evaluate_candidate(b, b)["ai_tell_count"], 3)

    def test_ranking_signals(self):
        def rank(**kwargs):
            return Candidate("t", .9, .1, "human", 0, (), **kwargs).rank(.82)
        self.assertGreater(rank(), rank(meaning_score=.8))
        self.assertGreater(rank(meaning_score=.8), rank(ai_tells=2))
        self.assertGreater(rank(ai_tells=2), rank(judge_verdict="reject"))


class Assignment(unittest.TestCase):
    def test_span_protection(self):
        expressions = ["p < 0.05", "p = .001", "r = 0.82", "t(24) = 2.13", "F(2, 45) = 4.10",
                       "SD = 1.4", "N = 120", "$x + y$", chr(96)+"foo()"+chr(96), "Table 1",
                       "Figure 2", "Fig. 3", "Equation 4", "Appendix A", "Section 2.1"]
        source = "; ".join(expressions)
        masked, mapping = mask(source, SAFE)
        self.assertCountEqual(mapping.values(), expressions)
        self.assertEqual(restore(masked, mapping), (source, []))
        self.assertIn("missing_statistics", differences(source, source.replace("<", ">"), SAFE))

    def test_headers(self):
        for line in ("ENG 101", "PSY-201", "Professor Long", "Dr. Brown", "Instructor Kim",
                     "January 3, 2025", "3 January 2025", "12/30/26", "Word Count: 2,150"):
            self.assertTrue(is_assignment_protected_block(line, 4), line)
            self.assertFalse(is_assignment_protected_block(line, 5), line)
        for line in ("Question 1:", "Q1.", "Part A:", "Prompt 1: Explain the issue."):
            self.assertTrue(is_assignment_protected_block(line, 25))
        self.assertFalse(is_assignment_protected_block("In 2024 the team finished its research."))

    def test_docx_reordered_styles_and_headers(self):
        doc = Document()
        doc.add_paragraph("Question 1: " + SOURCE)
        p = doc.add_paragraph("Before we explain ")
        p.add_run("The Odyssey").italic = True
        p.add_run(" consider the impact of ")
        r = p.add_run("migration")
        r.bold = True
        r.font.name = "Cambria"
        p.add_run(" as an example of ")
        p.add_run("movement").underline = True
        p.add_run(" in discussions about cultural change throughout history.")
        units, targets, kept, _ = sw.DP.plan_docx(doc, T.Planner(), assignment_safe=True)
        self.assertEqual((len(units), kept["assignment"]), (1, 1))
        changed = "We discuss migration and movement in The Odyssey as examples of cultural change."
        sw.DP.apply_docx_rewrites(targets, {1: changed}, format_preset="preserve")
        buffer = BytesIO()
        doc.save(buffer)
        reopened = Document(buffer)
        self.assertEqual(reopened.paragraphs[0].text, "Question 1: " + SOURCE)
        result = reopened.paragraphs[1]
        self.assertEqual(result.text, changed)
        runs = {r.text: r for r in result.runs}
        self.assertTrue(runs["migration"].bold and runs["movement"].underline and runs["The Odyssey"].italic)
        self.assertEqual(runs["migration"].font.name, "Cambria")
        self.assertFalse(result.runs[0].italic or result.runs[0].bold)


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.primary = Mock(analyze=Mock(return_value=score(.95)))
        self.fast = Mock(analyze=Mock(return_value=score(.94)))
        self.server = Mock(return_value=("url", object(), False))
        self.stop = Mock()
        self.generate = Mock(side_effect=lambda url, text, **kw: draw(text, text))
        self.load = Mock(side_effect=lambda pref, running, key, ctx:
                         (self.fast if key == "desklib" else self.primary, "cpu", key, key))
        registry = dict(humanizers=[dict(id=k, installed=True) for k in (FIRST, SECOND)],
                        detectors=[dict(id="desklib", installed=True)])
        for obj, name, value in [
            (sw, "_load_mesmer_ctx", self.load), (sw, "_acquire_server", self.server),
            (sw, "_stop_ephemeral", self.stop), (sw.HT, "complete_piece", self.generate),
            (sw.models, "resolve", lambda key: {"id": key or FIRST}),
            (sw.models, "registry", lambda: registry), (sw, "emit", Mock()),
        ]:
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def run_text(self, text=SOURCE, **kwargs):
        return sw.action_humanize_text(dict(text=text, best_of=1, **kwargs))

    def test_assignment_freezes_prompt_and_top_lines(self):
        prefix = "ENG 101\nDr. Smith\nJanuary 3, 2025\n\nQuestion 1: " + SOURCE + "\n\n"
        self.generate.side_effect = [draw(EDIT, OTHER)]
        result = self.run_text(prefix + OTHER, assignment_safe=True)
        self.assertEqual(self.generate.call_args.args[1], OTHER)
        self.assertEqual(result["text"], prefix + EDIT)

    def test_docx_worker_preserves_header_and_body_runs(self):
        document = Document()
        heading = "Prompt 1: Explain the trade—off and comment on all of the supporting evidence in the article."
        document.add_paragraph(heading)
        paragraph = document.add_paragraph("The committee did not approve additional spending on the ")
        paragraph.add_run("public library").italic = True
        paragraph.add_run(" until the budget was reviewed in detail.")
        raw = BytesIO()
        document.save(raw)
        self.generate.side_effect = [draw(EDIT, OTHER)]
        with (patch.object(Path, "read_bytes", return_value=raw.getvalue()),
              patch.object(sw.DP, "save_document", return_value=Path("out.docx")) as save):
            result = sw.action_humanize_files(dict(paths=["input.docx"], output_path="out.docx",
                                                   best_of=1, assignment_safe=True, mode="humanize_only"))
        item = result["files"][0]
        self.assertEqual(item["status"], "ok", item.get("error"))
        self.assertEqual(item["preflight"]["sections_rewritten"], 1)
        staged = save.call_args.args[0]
        self.assertEqual(staged.paragraphs[0].text, heading)
        self.assertEqual(staged.paragraphs[1].text, EDIT)
        self.assertEqual([r.text for r in staged.paragraphs[1].runs if r.italic], ["public library"])

    def test_reject_retry_and_preflight(self):
        self.generate.side_effect = [draw(OTHER.replace("not ", ""), OTHER), draw(EDIT, OTHER)]
        result = self.run_text(OTHER, assignment_safe=True, candidates_preview=True)
        self.assertEqual(result["text"], EDIT)
        self.assertIn("judge_polarity_flip", result["candidates_preview"][0]["candidates"][-1]["issues"])
        self.assertEqual(result["pieces"][0]["judge"]["verdict"], "approve")
        card = result["preflight"]
        self.assertEqual(card["word_delta"], card["words_after"] - card["words_before"])
        self.assertEqual(card["sections_rewritten"], 1)
        self.assertTrue(card["budget_ok"] and card["preservation_ok"])
        self.assertEqual(jobs.compact(result, "summary")["preflight"], card)

    def test_rejected_drift_preserves_source(self):
        self.generate.side_effect = [draw("Ancient ships crossed the ocean during a violent storm.")]
        result = self.run_text(max_rerolls=0)
        self.assertEqual(result["text"], SOURCE)
        self.assertIn("judge_meaning_drift", result["pieces"][0]["issues"])
        self.assertEqual(result["preflight"]["sections_rewritten"], 0)

    def test_scope_and_skip(self):
        with self.assertRaisesRegex(ValueError, "rewrite_scope"):
            self.run_text(rewrite_scope="some")
        result = self.run_text(SOURCE + "\n\n" + OTHER, rewrite_scope="flagged_only", score_before=False)
        self.server.assert_not_called()
        self.load.assert_called_once()
        self.assertEqual(result["preflight"]["sections_preserved_human"], 2)
        self.assertTrue(all(p["status"] == "preserved_human" for p in result["pieces"]))

    def test_selective_rewrite_preserves_whitespace(self):
        self.primary.analyze.side_effect = lambda t: score(.1 if t == OTHER else .93)
        self.generate.side_effect = [draw(EDIT, OTHER)]
        result = self.run_text(SOURCE + "  \r\n\r\n" + OTHER, rewrite_scope="flagged_only")
        self.assertEqual(result["text"], SOURCE + "  \r\n\r\n" + EDIT)
        self.assertEqual(result["preflight"]["sections_preserved_human"], 1)

    def test_only_weakest_unfrozen(self):
        parts = [SOURCE, OTHER, SOURCE.replace("worker", "student")]
        doc = "\n\n".join(parts)
        self.primary.analyze.side_effect = lambda t: score(.1 if t == doc else .99 if t == OTHER else .84)
        self.run_text(doc, rewrite_scope="flagged_only", max_rerolls=0)
        self.assertEqual([c.args[1] for c in self.generate.call_args_list], [parts[0], parts[2]])

    def test_consensus_and_missing_optional(self):
        self.fast.analyze.return_value = score(.3)
        result = self.run_text(consensus_gate=True, max_rerolls=0)
        self.assertIn("consensus_below_target", result["issues"])
        self.assertEqual(result["preflight"]["detector_consensus"],
                         dict(enabled=True, passed=False, scores={"4b": .95, "desklib": .3}))
        with patch.object(engine, "installed", return_value=False):
            result = self.run_text(consensus_gate=True)
        self.assertTrue(result["preflight"]["detector_consensus"]["passed"])

    def test_residency_and_primary_verification(self):
        self.fast.analyze.return_value = score(.25)
        result = self.run_text(max_rerolls=2)
        self.assertEqual(self.generate.call_count, 3)
        self.server.assert_called_once()
        self.stop.assert_called_once()
        self.assertEqual([c.args[2] for c in self.load.call_args_list], ["desklib", "4b"])
        self.assertEqual(result["pieces"][0]["mesmer_human"], .95)

    def test_filter_consensus_no_reload(self):
        self.fast.analyze.return_value = score(.4)
        result = self.run_text(consensus_gate=True, max_rerolls=1)
        self.assertEqual([c.args[2] for c in self.load.call_args_list], ["desklib", "4b"])
        self.assertIn("consensus_below_target", result["issues"])
        self.assertEqual(result["preflight"]["detector_consensus"]["scores"]["desklib"], .4)

    def test_primary_desklib_stays_resident(self):
        self.fast.analyze.return_value = score(.3)
        result = self.run_text(detector_model="desklib")
        self.load.assert_called_once()
        self.server.assert_called_once()
        self.stop.assert_called_once()
        self.assertEqual(result["detector_model_used"], "desklib")

    def test_filter_unavailable_falls_back(self):
        def load(pref, running, key, ctx):
            if key == "desklib":
                raise FileNotFoundError("missing")
            return self.primary, "cpu", key, key
        self.load.side_effect = load
        result = self.run_text()
        self.assertEqual(result["status"], "ok")
        self.stop.assert_called_once()

    def test_explicit_minimum_applies_to_fragments(self):
        self.generate.side_effect = [draw("Lost")]
        result = self.run_text(min_meaning_score=.5, max_rerolls=0)
        self.assertEqual(result["text"], SOURCE)
        self.assertIn("judge_meaning_drift", result["pieces"][0]["issues"])

    def test_escalation_switch_and_cleanup(self):
        self.fast.analyze.return_value = score(.25)
        result = self.run_text(cross_model_escalation=True)
        self.assertEqual([c.kwargs["options"]["model_id"] for c in self.generate.call_args_list],
                         [FIRST, FIRST, SECOND])
        self.assertEqual(result["escalated_model_id"], SECOND)
        self.assertEqual(result["preflight"]["escalated_model_id"], SECOND)
        self.assertEqual(self.stop.call_count, 2)

    def test_external_server_never_switched(self):
        self.server.return_value = ("url", None, True)
        self.fast.analyze.return_value = score(.1)
        result = self.run_text(cross_model_escalation=True)
        self.assertIsNone(result["escalated_model_id"])
        self.stop.assert_not_called()

    def test_desklib_cleanup_on_exception(self):
        self.fast.analyze.side_effect = RuntimeError("analysis failed")
        with self.assertRaises(RuntimeError):
            self.run_text(detector_model="desklib")
        self.stop.assert_called_once()

    def test_parallel_order_and_slot_bound(self):
        self.assertEqual([sw.HT.parallel_slots(n) for n in (4096, 8192, 16384)], [2, 2, 1])
        barrier = threading.Barrier(2, timeout=3)
        second_done = threading.Event()
        def generate(url, text, seed, **opts):
            barrier.wait()
            if seed == 173:
                self.assertTrue(second_done.wait(2))
            else:
                second_done.set()
            return seed
        self.generate.side_effect = generate
        req = dict(model_id=FIRST, best_of=2)
        draws = engine.draw([T.Unit(1, SOURCE, "body", 1)], req, None, {1: Budget()}, 0)
        self.assertEqual(draws[1], [173, 10180])

    def test_bridge_cpu_fallback(self):
        mgr = bridge.GPUResidentManager()
        mgr.llama_managed = True
        with (patch.object(bridge, "is_warm_server_online", return_value=True),
              patch.object(bridge, "_query_free_vram_gib", return_value=.25),
              patch.object(bridge, "_normalize_detector_model", return_value="desklib"),
              patch.object(mgr, "_mesmer_rpc", return_value={"device": "cpu"}) as rpc,
              patch.object(mgr, "_stop_managed_llama_sync") as stop):
            mgr.acquire_detector("desklib")
        stop.assert_not_called()
        self.assertEqual(rpc.call_args.args[0]["device_pref"], "cpu")

    def test_openbot_explicit_options(self):
        with patch.object(openbot, "call", side_effect=lambda route, payload: payload):
            req = openbot.submit_job("rewrite", "id", text=SOURCE, options={"assignment_safe": False},
                                     rewrite_scope="flagged_only", assignment_safe=True,
                                     consensus_gate=True, cross_model_escalation=True)
        self.assertEqual(req["rewrite_scope"], "flagged_only")
        self.assertTrue(req["assignment_safe"] and req["consensus_gate"] and req["cross_model_escalation"])
