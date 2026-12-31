"""Offline regression tests. All inference, HTTP and process launches are fakes."""

import asyncio
import contextlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(ROOT / p) for p in ("backend", "mcp_bridge", "mcp_bridge/hermes_setup", "mcp_bridge/openbot_setup")
]
import studio_worker as sw
import rewrite_engine as engine
import bridge_server as bridge
import job_protocol as jobs
import openbot_mcp_stdio as openbot
import mesmer_worker
import humanizer_client as client
import pptx_text_bridge as slides
import document_io as office
from validation import differences, mask, restore, Budget
from ranking import candidate_rank
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.enum.text import WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE


class ASGIClient:
    def __init__(self, app):
        self.app = app

    async def get(self, path, **kwargs):
        return await self.post(path, method="GET", **kwargs)

    async def post(self, path, method="POST", content=b"", headers=None, **kwargs):
        path, _, query = path.partition("?")
        if "json" in kwargs:
            content = json.dumps(kwargs["json"]).encode()
        hdr = {"Host": "127.0.0.1:8765", "Authorization": "Bearer test", **(headers or {})}
        scope = dict(
            type="http",
            http_version="1.1",
            method=method,
            path=path,
            scheme="http",
            headers=[(k.lower().encode(), v.encode()) for k, v in hdr.items()],
            query_string=query.encode(),
        )
        sent = []

        async def receive():
            return dict(type="http.request", body=content)

        async def send(event):
            sent.append(event)

        await self.app(scope, receive, send)
        return SimpleNamespace(status_code=sent[0]["status"], json=lambda: json.loads(sent[-1]["body"]))


spec = importlib.util.spec_from_file_location(
    "proxy", ROOT / "mcp_bridge/hermes_setup/local-humanizer-proxy.py"
)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)
T = sw.T
DP = sw.DP
HT = sw.HT
SOURCE = "Every worker on this team needs access to the original instructions before starting the next stage of this detailed project."


def score(n):
    return dict(
        status="ok",
        verdict="human" if n > 0.8 else "ai",
        probs=dict(human=n, ai=1 - n, ai_edited=0),
        sentences=[],
        words=12,
        flagged_fraction=0,
    )


def draw(s, source=SOURCE):
    return s, T.check(source, s), dict(tps=10)


class Core(unittest.TestCase):
    def setUp(self):
        self.det = Mock()
        self.det.analyze.return_value = score(0.95)
        for obj, name, value in [
            (sw, "_acquire_server", ("url", None, False)),
            (sw, "_load_mesmer_ctx", (self.det, "cpu", "4b", "Fake")),
            (sw.models, "resolve", dict(id="humanizer-12b")),
            (sw, "emit", None),
        ]:
            p = patch.object(obj, name, return_value=value)
            p.start()
            self.addCleanup(p.stop)

    def test_gate_order(self):
        self.assertGreater(candidate_rank([], 0.95, 0.85, 99), candidate_rank([], 0.84, 0.85))
        self.assertGreater(candidate_rank([], 0.01), candidate_rank(["fact"], 0.99))

    def test_number_multisets(self):
        for new in ["$17", "17.00", "$17.00 $17.00", "$17.00 and 350 dollars", ""]:
            self.assertTrue(differences("$17.00", new), new)
        for a, b in [("18%", "18"), ("5 kg", "5 mg"), ("5 5", "5"), ("25 USD", "25 EUR")]:
            self.assertTrue(differences(a, b))
        self.assertFalse(bridge._piece_preservation_stats([{"added_numbers": ["350"]}])["numbers_preserved"])
        self.assertGreater(sw._fact_penalty({"added_numbers": ["350"]}), 0)

    def test_short_quote_url_term_and_cite(self):
        original = '“Yes” "No" (Doe, 2021) [3] $17.00 https://x.test/a Test Product'
        opts = dict(locked_terms=["Test Product"])
        masked, mapping = mask(original, opts)
        for v in ["Yes", "No", "Doe", "17", "https", "Product"]:
            self.assertNotIn(v, masked)
        self.assertEqual(restore(masked, mapping), (original, []))
        self.assertIn("missing_locked_terms", differences(original, original.lower(), opts))

    def test_no_unmasked_retry(self):
        with patch.object(
            HT.urllib.request, "urlopen", side_effect=lambda *a, **kw: io.BytesIO(b'{"content":"Lost."}')
        ) as post:
            HT.complete_piece("http://local", "Pay $17.00 today.", 42, retries=2)
        self.assertEqual(post.call_count, 3)
        for call in post.call_args_list:
            self.assertNotIn(b"$17.00", call.args[0].data)

    def test_smaug(self):
        with patch.object(
            HT.urllib.request,
            "urlopen",
            return_value=io.BytesIO(b'{"choices":[{"message":{"content":"Fresh<end_of_turn>"}}]}'),
        ) as post:
            out, _, _ = HT.complete_piece(
                "http://local", "Draft", 3, retries=0, options={"model_id": sw.models.SMAUG}
            )
        req = post.call_args.args[0]
        self.assertTrue(req.full_url.endswith("/v1/chat/completions"))
        payload = json.loads(req.data)
        self.assertEqual(payload["messages"][0]["content"], sw.models.SMAUG_PROMPT.format(text="Draft"))
        self.assertEqual((out, payload["top_k"], payload["stop"]), ("Fresh", 64, ["<end_of_turn>"]))

    def test_word_limits(self):
        b = Budget.parse(dict(min_words=200, max_words=300, word_count_mode="range"))
        self.assertTrue(b.issues(325))
        split = b.allocate([75, 125], 25, [10, 30])
        self.assertEqual(sum(x.high for x in split), 275)
        self.assertEqual(sum(x.low for x in split), 175)
        self.assertTrue(Budget.parse(dict(target_words=20, word_count_mode="exact")).issues(21))
        with self.assertRaises(ValueError):
            Budget.parse(dict(min_words=200, max_words=100))

    def test_unset_floor_keeps_flexible_length_checks(self):
        self.assertEqual(Budget().allocate([30, 50], 4, [2, 3]), [Budget(), Budget()])
        split = Budget(high=9).allocate([30, 50], 4, [2, 3])
        self.assertEqual(split, [Budget(high=2), Budget(high=3)])
        for high in (0, 8):
            with self.assertRaisesRegex(ValueError, "max_words"):
                Budget(high=high).allocate([30, 50], 4, [2, 3])
        original = SOURCE + " " + SOURCE + " 42"
        unit = T.Unit(1, original, "prose", 1)
        for out, issue in [("Only 42", "too_short"), ((SOURCE + " ") * 6 + "42", "too_long")]:
            with patch.object(HT, "complete_piece", return_value=draw(out, original)) as generate:
                data, _ = engine.rewrite(
                    dict(best_of=1, max_rerolls=0), None, original, [unit], lambda v: v[1]
                )
            self.assertEqual(generate.call_args.kwargs["budget"], Budget())
            self.assertIn(issue, data["pieces"][0]["issues"])
            self.assertEqual(data["text"], original)

    def test_completion_keeps_source_clean_and_chat_keeps_context(self):
        context = ("A" * 500, "Z" * 500)
        options = dict(reading_level="college", model_id="humanizer-12b")
        kwargs = dict(context=context, budget=Budget(1, 8), retries=0, options=options)
        builder = Mock(side_effect=HT.promptfmt.legacy_prompt)
        with (
            patch.object(HT.promptfmt, "load_for_model", return_value=(builder, "legacy")),
            patch.object(HT.urllib.request, "urlopen", return_value=io.BytesIO(b'{"content":"New."}')) as post,
        ):
            HT.complete_piece("http://local", "Draft.", 1, **kwargs)
        builder.assert_called_once_with("Draft.")
        prompt = json.loads(post.call_args.args[0].data)["prompt"]
        self.assertTrue(prompt.endswith(HT.promptfmt.legacy_prompt("Draft.")))
        for marker in ("Read-only context", *context):
            self.assertNotIn(marker, prompt)
        options["model_id"] = sw.models.SMAUG
        reply = io.BytesIO(b'{"choices":[{"message":{"content":"New."}}]}')
        with patch.object(HT.urllib.request, "urlopen", return_value=reply) as post:
            HT.complete_piece("http://local", "Draft.", 1, **kwargs)
        system, user = json.loads(post.call_args.args[0].data)["messages"]
        for marker in ("Use at least 1", "Use at most 8", "college", *context):
            self.assertIn(marker, system["content"])
        self.assertEqual(user["content"], sw.models.SMAUG_PROMPT.format(text="Draft."))

    def test_review_original_and_preview(self):
        with patch.object(HT, "complete_piece", return_value=draw(SOURCE + " It cost 350 dollars.")):
            data = sw.action_humanize_text(dict(text=SOURCE, candidates_preview=True, max_rerolls=0))
        self.assertEqual(data["text"], SOURCE)
        self.assertEqual(data["status"], "review_required")
        self.assertIn("350", str(data["issues"]))
        self.assertFalse(data["candidates_preview"][0]["candidates"][0]["preservation_ok"])

    def test_rebalance(self):
        u = [T.Unit(1, "one two three", "body", 1), T.Unit(2, "four five six", "body", 2)]
        with patch.object(
            HT,
            "complete_piece",
            side_effect=[draw("alpha beta"), draw("three four five six"), draw("three four five")],
        ):
            data, _ = engine.rewrite(
                dict(best_of=1, max_words=5, max_rerolls=1),
                None,
                "one two three four five six",
                u,
                lambda v: v[1] + " " + v[2],
            )
        self.assertLessEqual(data["word_count"], 5)

    def test_rollback_all_stats(self):
        unit = T.Unit(1, "Original text", "prose", 1)
        self.det.analyze.side_effect = lambda t: score(
            {"First": 0.4, "Better locally": 0.99, "doc First": 0.7, "doc Better locally": 0.2}.get(t, 0.1)
        )
        with patch.object(HT, "complete_piece", side_effect=[draw("First"), draw("Better locally")]):
            result, _ = engine.rewrite(
                dict(best_of=1, max_rerolls=1), None, "doc Original text", [unit], lambda v: "doc " + v[1]
            )
        self.assertEqual(result["text"], "doc First")
        self.assertEqual(result["pieces"][0]["words_out"], 1)
        self.assertEqual(result["pieces"][0]["mesmer_human"], 0.4)
        self.assertEqual(result["rerolled_improved"], 0)

    def test_surgical_rejection_still_tries_later_rounds(self):
        scores = {SOURCE: 0.65, "First": 0.50, "Second": 0.60, "Third": 0.94}
        self.det.analyze.side_effect = lambda text: score(scores[text])
        with patch.object(HT, "complete_piece", side_effect=[draw(s) for s in ("First", "Second", "Third")]):
            result = sw.action_surgical_reroll(
                dict(text=SOURCE, target_paragraphs=[0], candidates=1, max_rerolls=2)
            )
        self.assertEqual(result["text"], "Third")
        self.assertEqual(result["reroll_rounds"], 2)
        self.assertEqual(result["modified_paragraphs"], [0])

    def test_valid_lower_score_beats_invalid_snapshot(self):
        self.det.analyze.side_effect = lambda text: score(0.88 if text == "Fixed" else 0.99)
        unit = T.Unit(1, SOURCE, "prose", 1)
        with patch.object(HT, "complete_piece", side_effect=[draw("Lost 77"), draw("Fixed")]):
            result, _ = engine.rewrite(dict(best_of=1, max_rerolls=1), None, SOURCE, [unit], lambda v: v[1])
        self.assertEqual(result["text"], "Fixed")
        self.assertEqual(result["status"], "ok")
        with patch.object(HT, "complete_piece", return_value=draw("Fixed")):
            result = sw.action_surgical_reroll(
                dict(text=SOURCE, target_paragraphs=[0], candidates=1, max_words=3)
            )
        self.assertEqual(result["text"], "Fixed")
        self.assertEqual(result["word_count"], 1)

    def test_whole_document_diff_cannot_displace_valid_snapshot(self):
        unit = T.Unit(1, SOURCE, "prose", 1)
        self.det.analyze.side_effect = lambda text: score(0.6 if text == "First" else 0.99)
        with patch.object(HT, "complete_piece", side_effect=[draw("First"), draw("Second")]):
            result, _ = engine.rewrite(
                dict(best_of=1, max_rerolls=1), None, SOURCE, [unit],
                lambda v: v[1] + (" 99" if v[1] == "Second" else ""),
            )
        self.assertEqual(result["text"], "First")
        self.assertEqual(result["pieces"][0]["mesmer_human"], 0.6)

    def test_rendered_violation_can_be_fixed_despite_higher_local_score(self):
        unit = T.Unit(1, SOURCE, "prose", 1)
        self.det.analyze.side_effect = lambda text: score(0.88 if text == "Fixed" else 0.99)
        with patch.object(HT, "complete_piece", side_effect=[draw("First"), draw("Fixed")]):
            result, _ = engine.rewrite(
                dict(best_of=1, max_rerolls=1), None, SOURCE, [unit],
                lambda v: v[1] + (" 99" if v[1] == "First" else ""),
            )
        self.assertEqual(result["text"], "Fixed")
        self.assertEqual(result["status"], "ok")

    def test_humanize_file_start_contract(self):
        paths = ["folder/a.docx", "folder/b.txt"]
        with patch.object(sw, "rewrite_file", side_effect=[ValueError("bad input"), {}]):
            sw.action_humanize_files(dict(paths=paths))
        events = [call.args[0] for call in sw.emit.call_args_list]
        self.assertEqual([e["type"] for e in events], ["file_start", "file_done"] * 2)
        for i, path in enumerate(paths):
            self.assertEqual(events[i * 2], dict(type="file_start", index=i, name=Path(path).name, total_files=2))

    def test_sentence(self):
        self.det.analyze.side_effect = lambda s: score({"Bad": 0.84, "Good": 0.95}.get(s, 0.99))
        with patch.object(
            HT, "complete_piece", side_effect=[draw("Bad"), draw("Good"), draw("Lost 350")]
        ) as generate:
            result = sw.action_sentence_reroll(dict(text="A. Target. B.", span=[3, 10], num_candidates=3))
        self.assertEqual([c["text"] for c in result["candidates"]], ["Good", "Bad", "Lost 350"])
        self.assertEqual(generate.call_args.kwargs["context"], ("A. ", " B."))

    def test_strict_before_save(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "original.docx"
            doc = Document()
            doc.add_paragraph(SOURCE)
            doc.save(path)
            with (
                patch.object(HT, "complete_piece", return_value=draw(SOURCE)),
                patch.object(sw, "_has_mesmer_9b", return_value=False),
            ):
                data = sw.rewrite_file(path, dict(acceptance_policy="require_strict"), None)
            self.assertIsNone(data["output"])
            self.assertIn("unavailable", data["strict_9b_skip_reason"])
            self.assertEqual(len(list(Path(td).glob("*.docx"))), 1)

    def test_presets_and_skipped_titles(self):
        with patch.object(HT, "complete_piece", return_value=draw(SOURCE)):
            result = sw.action_humanize_presentation(
                dict(items=[{"kind": "title", "text": "Heading"}, {"kind": "body", "text": SOURCE}])
            )
        self.assertEqual(result["items"][0]["skipped_reason"], "title_preserved")
        self.assertEqual(result["items"][1]["humanized_text"], SOURCE)

    def test_multi_detector(self):
        with patch.object(
            sw,
            "_load_mesmer_ctx",
            side_effect=[
                (self.det, "cpu", "4b", "A"),
                (Mock(analyze=lambda t: score(0.1)), "cuda", "desklib", "B"),
            ],
        ):
            result = sw.action_detect_text(dict(text=SOURCE, detectors=["4b", "desklib"]))
        self.assertEqual(result["mesmer"]["probs"]["human"], 0.95)
        self.assertEqual(result["detectors"]["desklib"]["probs"]["human"], 0.1)

    def test_missing_optional_detector_keeps_batch(self):
        with patch.object(
            sw,
            "_load_mesmer_ctx",
            side_effect=[(self.det, "cpu", "4b", "A"), FileNotFoundError("Desklib weights unavailable")],
        ):
            result = sw.action_detect_batch(dict(items=[dict(text=SOURCE)], detectors=["4b", "desklib"]))
        scores = result["items"][0]["detectors"]
        self.assertEqual(scores["4b"]["probs"]["human"], 0.95)
        self.assertEqual(scores["desklib"]["status"], "unavailable")
        self.assertIsNone(scores["desklib"]["probs"]["human"])

    def test_presentation_failed_gate_keeps_exact_input(self):
        source = "   " + SOURCE + "   "
        with patch.object(HT, "complete_piece", return_value=draw(SOURCE + " 777")):
            result = sw.action_humanize_presentation(dict(items=[dict(text=source)], max_rerolls=0))
        self.assertEqual(result["status"], "review_required")
        self.assertEqual(result["items"][0]["humanized_text"], source)
        self.assertEqual(result["text"], source)

    def test_presentation_cleanup_precedes_validation_and_scoring(self):
        wrapped = '"- - A fresh\npoint for the team"'
        expected = "- A fresh point for the team"
        with patch.object(HT, "complete_piece", return_value=draw(wrapped)):
            result = sw.action_humanize_presentation(dict(items=[dict(kind="bullet", text="- " + SOURCE)]))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["items"][0]["humanized_text"], expected)
        self.assertEqual(result["text"], expected)
        self.det.analyze.assert_any_call(expected)
        self.assertEqual(sw._clean_pres_output('“Keep”', "title", source='“Keep”'), '“Keep”')

    def test_presentation_reports_final_item_preservation_diffs(self):
        original = 'Read "Yes" at https://a.test for 42 topics [3]'
        changed = "Read the updated list of 15 topics"
        # Simulate a renderer returning a changed item independently of the candidate gate.
        with patch.object(sw, "rewrite", return_value=(dict(pieces=[], rerolled_chunks=0), {0: changed})):
            result = sw.action_humanize_presentation(dict(mode="humanize", items=[dict(text=original)]))
        item = result["items"][0]
        self.assertEqual(item["missing_numbers"], ["42", "3"])
        self.assertEqual(item["added_numbers"], ["15"])
        self.assertEqual(item["missing_urls"], ["https://a.test"])
        self.assertEqual(item["missing_quotes"], ['"Yes"'])
        self.assertEqual(item["missing_citations"], ["[3]"])

    def test_owner_unloads(self):
        host = Mock()
        sw.release_detector(sw.ModelOwner(host))
        host.unload.assert_called_once()


class Documents(unittest.TestCase):
    def test_independent_stripping(self):
        for image, page in [(True, False), (False, True), (True, True)]:
            d = Document()
            p = d.add_paragraph("Keep ")
            p._p.append(OxmlElement("w:bookmarkStart"))
            r = p.add_run("me")
            r._r.append(OxmlElement("w:drawing"))
            r._r.append(OxmlElement("w:pict"))
            r.add_break(WD_BREAK.PAGE)
            r.add_break()
            DP.clean_docx_formatting(d, image, "preserve", page)
            self.assertIn("Keep me", d.paragraphs[0].text)
            self.assertEqual(len(p._p.xpath(".//w:br")), 1 + int(not page))
            self.assertEqual(bool(p._p.xpath(".//w:drawing | .//w:pict")), not image)
            self.assertTrue(p._p.xpath(".//w:bookmarkStart"))

    def test_references_reset_and_table(self):
        d = Document()
        d.add_paragraph("Brief prose.")
        d.add_heading("Works Cited", 1)
        d.add_paragraph("Bibliography " + SOURCE)
        d.add_table(1, 1).cell(0, 0).text = "Excluded " + SOURCE
        d.add_heading("Appendix", 1)
        d.add_paragraph(SOURCE)
        d.add_table(1, 1).cell(0, 0).text = "Included " + SOURCE
        prose = sw._extract_docx_prose_only(d)
        self.assertNotIn("Bibliography", prose)
        self.assertNotIn("Excluded", prose)
        self.assertIn("Brief prose.", prose)
        self.assertIn("Included", prose)
        self.assertEqual(len(DP.plan_docx(d, T.Planner())[0]), 2)

    def test_inline_runs_and_link(self):
        d = Document()
        p = d.add_paragraph("Old ")
        style = p.add_run("anchor")
        style.italic = True
        link = OxmlElement("w:hyperlink")
        link.set(
            qn("r:id"), p.part.relate_to("https://x.test", RELATIONSHIP_TYPE.HYPERLINK, is_external=True)
        )
        link.append(style._r)
        p._p.append(link)
        p.add_run(" word").bold = True
        DP.apply_docx_rewrites({0: (p, [1], " ", False)}, {1: "New anchor word"}, format_preset="preserve")
        self.assertEqual(p.text, "New anchor word")
        self.assertEqual(style.text, "anchor")
        self.assertTrue(style.italic and p.runs[-1].bold)

    def test_pptx_runs(self):
        p = SimpleNamespace(runs=[SimpleNamespace(text=t) for t in ["Old ", "bold", " end"]])
        slides._patch_paragraph_preserve_style(p, "New bold ending")
        self.assertEqual(p.runs[1].text, "bold")
        self.assertEqual("".join(r.text for r in p.runs), "New bold ending")

    def test_unique_atomic_reopen(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "same.docx"
            a = DP.save_document(Document(), path)
            b = DP.save_document(Document(), path)
            self.assertNotEqual(a, b)
            self.assertIsNotNone(Document(a))
            with self.assertRaises(Exception):
                office.atomic_output(path, lambda t: t.write_bytes(b"bad"), Document)
            self.assertEqual(len(list(Path(td).iterdir())), 2)


class Detector(unittest.TestCase):
    def test_token_coverage(self):
        import mesmer_detector as md
        from torch import zeros

        d = object.__new__(md.Detector)
        d.max_len = 1024
        d.budget = 2048
        d.eos_id = d.pad_id = 0
        d.pad_to = 1
        d.device = "cpu"
        d.policy = dict(t_unit=0.5, t_ai=0.5, t_edited=0.5)
        d._encode = lambda texts: [list(range(2077))]
        d._autocast = contextlib.nullcontext
        d._forward_both = lambda x, lens, units: (zeros((len(units), 3)), zeros((len(units), 1, 3)))
        result = d.analyze("A very long sentence.")
        self.assertEqual(result["coverage"]["tokens"], 2077)
        self.assertEqual(result["coverage"]["windows"], 3)
        self.assertEqual(result["sentences"][0]["end"], 21)
        self.assertIsNone(d.analyze("")["probs"]["human"])
        self.assertEqual(d.analyze("  ")["status"], "insufficient_text")

    def test_transport_cleanup(self):
        for failure in (BrokenPipeError(), OSError(22, "bad pipe")):
            host = Mock()
            host.handle.return_value = {"ok": True}
            with (
                patch.object(mesmer_worker, "PersistentMesmerHost", return_value=host),
                patch("sys.stdin", io.StringIO('{"cmd":"ping","request_id":"abc"}\n')),
                patch("sys.stdout") as stdout,
            ):
                stdout.write.side_effect = failure
                self.assertEqual(mesmer_worker.main(), 0)
                self.assertIn("abc", stdout.write.call_args.args[0])
            host.unload.assert_called_once()

    def test_rpc_does_not_restart_on_application_error(self):
        mgr = bridge.GPUResidentManager()
        proc = Mock()
        proc.stdout.readline.side_effect = lambda: json.dumps(
            dict(
                request_id=json.loads(proc.stdin.write.call_args.args[0])["request_id"],
                ok=False,
                error="bad model",
            )
        )
        with (
            patch.object(mgr, "_ensure_mesmer_proc", return_value=proc),
            patch.object(mgr, "_stop_mesmer_sync") as stop,
        ):
            with self.assertRaisesRegex(RuntimeError, "bad model"):
                mgr._mesmer_rpc(dict(cmd="ensure"))
            stop.assert_not_called()

    def test_rpc_deadline(self):
        mgr = bridge.GPUResidentManager()
        mgr.rpc_timeout = 0.02
        proc = Mock()
        event = threading.Event()
        proc.stdout.readline.side_effect = lambda: event.wait(1)
        with (
            patch.object(mgr, "_ensure_mesmer_proc", return_value=proc),
            patch.object(mgr, "_stop_mesmer_sync", side_effect=event.set),
        ):
            with self.assertRaises(ConnectionError):
                mgr._mesmer_rpc({}, False)


class Clients(unittest.TestCase):
    def test_openbot_preserves_options_text_and_forwards_compact(self):
        opts = {"text": SOURCE}
        with patch.object(openbot, "call") as call:
            openbot.submit_job("rewrite", "key", options=opts)
            self.assertEqual(call.call_args.args[1]["text"], SOURCE)
            openbot.submit_job("rewrite", "key", text="", options=opts)
            self.assertEqual(call.call_args.args[1]["text"], "")
            self.assertEqual(opts, {"text": SOURCE})
            openbot.submit_job("rewrite_batch", "key", options={"items": []})
            self.assertNotIn("text", call.call_args.args[1])
            openbot.studio_status(False)
            call.assert_called_with("studio/status?compact=false")
            openbot.studio_status()
            call.assert_called_with("studio/status?compact=true")

    def test_proxy_rejects_oversized_request_before_read(self):
        handler = object.__new__(proxy.ResilienceProxyHandler)
        handler.rfile = Mock()
        handler._send_json = Mock()
        limit = 25 * 1024 * 1024
        handler.headers = {"Content-Length": str(limit + 1)}
        handler._forward_or_fallback()
        self.assertEqual(handler._send_json.call_args.args[0], 413)
        handler.rfile.read.assert_not_called()
        handler.headers = {"Content-Length": str(limit)}
        handler._read_body()
        handler.rfile.read.assert_called_once_with(limit)

    def test_fresh_warm_start_reports_model(self):
        mgr = bridge.GPUResidentManager()
        model = dict(id="humanizer-12b", file_path="test.gguf")
        with (
            patch.object(sw.models, "resolve", return_value=model),
            patch.object(sw.models, "matches", return_value=True),
            patch.object(bridge, "is_warm_server_online", side_effect=[False, True]),
            patch.object(bridge, "creation_time", return_value=1),
            patch.object(bridge, "OwnedProcess") as process,
            patch("builtins.open", return_value=io.BytesIO()),
        ):
            process.return_value.poll.return_value = None
            result = mgr.start_warm_llama_sync()
        self.assertFalse(result["already_running"])
        self.assertEqual(result["model_id"], model["id"])

    def test_proxy_ambiguous_read(self):
        with patch.object(proxy.http.client, "HTTPConnection") as conn:
            conn.return_value.getresponse.side_effect = TimeoutError()
            with self.assertRaises(proxy.TransmissionError):
                proxy._proxy_once("localhost", 1, "POST", "/api/jobs", {"Idempotency-Key": "abc"}, b"{}")
            self.assertEqual(conn.return_value.request.call_count, 1)
            self.assertIn("Idempotency-Key", conn.return_value.request.call_args.kwargs["headers"])

    def test_cli_exit_codes(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "bad.txt"
            for code, result in [
                (3, dict(bridge_offline=True)),
                (4, dict(status="review_required")),
                (5, dict(status="timeout")),
                (1, dict(error="bad")),
            ]:
                with (
                    patch.object(client, "_request_json", return_value=result),
                    patch("sys.argv", ["client", "humanize", "--text", SOURCE, "-o", str(out)]),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    self.assertEqual(client.main(), code)
                self.assertFalse(out.exists())

    def test_model_identity(self):
        model = {"file_path": "/models/requested.gguf"}
        for name, expected in [("other.gguf", False), ("requested.gguf", True)]:
            payload = io.BytesIO(json.dumps({"data": [{"id": name}]}).encode())
            with patch.object(sw.models.urllib.request, "urlopen", return_value=payload):
                self.assertEqual(sw.models.matches("http://localhost:8080", model), expected)

    def test_contract_covers_commands(self):
        rust = (ROOT / "src-tauri/src/main.rs").read_text(encoding="utf-8")
        registered = rust.split("tauri::generate_handler![", 1)[1].split("]", 1)[0]
        doc = (ROOT / "IPC_CONTRACT.md").read_text(encoding="utf-8")
        signatures = doc.split("interface Commands {", 1)[1].split("\n}", 1)[0]
        self.assertEqual(
            {name.strip() for name in registered.split(",") if name.strip()},
            set(re.findall(r"^  (\w+)\(", signatures, re.M)),
        )
        for name in sw.ACTIONS:
            self.assertIn(name, doc)

    def test_stop_owned_only(self):
        mgr = bridge.GPUResidentManager()
        with patch.object(bridge.subprocess, "run") as run:
            mgr._stop_managed_llama_sync(True)
            run.assert_not_called()
        proc = Mock()
        proc.poll.return_value = None
        mgr.llama_proc = proc
        mgr._stop_managed_llama_sync()
        proc.terminate.assert_called_once()

    def test_status_cache(self):
        with (
            patch.object(bridge, "query_gpu_info", side_effect=AssertionError),
            patch.object(bridge, "is_warm_server_online", side_effect=AssertionError),
        ):
            self.assertIn("gpu", bridge.get_studio_status())


class Bridge(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        jobs.JOBS.clear()
        jobs.KEYS.clear()
        bridge.GPU_LOCK = asyncio.Lock()
        self.app = bridge.build_app({"token": "test"})
        self.client = ASGIClient(self.app)

    async def test_mcp_unknown_job_errors(self):
        mcp = bridge.MCPServer(name="test")
        jobs.install(mcp, bridge)
        for name in ("get_job", "get_diagnostics", "cancel_job"):
            result = await mcp.call_tool(name, dict(job_id="absent"))
            self.assertEqual(json.loads(result.content[0].text), dict(error="Unknown job", job_id="absent"))
        self.assertEqual((await self.client.get("/api/jobs/absent")).status_code, 404)

    async def test_status_and_fallback_tool_signatures(self):
        mcp = bridge.MCPServer(name="test")
        with patch.object(bridge, "MCPServer", return_value=mcp):
            bridge.build_app({"token": "test"})
        fallback = {tool["name"]: tool["inputSchema"] for tool in proxy.FALLBACK_TOOLS}
        actual = {tool.name: tool.input_schema for tool in await mcp.list_tools()}
        self.assertEqual(set(actual), set(fallback))
        for name, schema in actual.items():
            fields = fallback[name]["properties"]
            self.assertEqual(set(schema["properties"]), set(fields), name)
            self.assertEqual(set(schema.get("required", [])), set(fallback[name].get("required", [])), name)
            for field, prop in schema["properties"].items():
                self.assertEqual(prop.get("default"), fields[field].get("default"), (name, field))
        state = dict(busy=False, queue_depth=2, extra="full")
        with patch.object(bridge, "get_studio_status", return_value=state):
            self.assertNotIn("extra", (await self.client.get("/api/studio/status")).json())
            self.assertEqual((await self.client.get("/api/studio/status?compact=false")).json(), state)

    async def test_middleware(self):
        for route in ("/mcp", "/api/jobs"):
            with patch.object(bridge, "MAX_BODY_BYTES", 4):
                self.assertEqual((await self.client.post(route, content=b"12345")).status_code, 413)
            for headers in ({"Host": "invalid"}, {"Origin": "https://bad.test"}):
                self.assertEqual((await self.client.post(route, headers=headers)).status_code, 403)
        self.assertEqual((await self.client.get("/api/models")).status_code, 200)

    async def test_async_dedupe_paging(self):
        flag = {"label": "ai", "text": "example"}
        raw = dict(mesmer=score(0.5), detectors={"4b": dict(score(0.5), sentences=[flag] * 3)})
        with patch.object(bridge, "run_engine_action", return_value=raw) as run:
            req = dict(operation="analyze", text=SOURCE, idempotency_key="one", max_rerolls=90)
            first = await self.client.post("/api/jobs", json=req)
            second = await self.client.post("/api/jobs", json=req)
            jid = first.json()["job_id"]
            self.assertEqual(second.json()["job_id"], jid)
            await jobs.JOBS[jid]["task"]
            self.assertEqual(run.await_count, 1)
            self.assertEqual(run.call_args.args[1]["max_rerolls"], 4)
            self.assertEqual(run.call_args.args[1]["text"], SOURCE)
            res = (await self.client.get("/api/jobs/" + jid)).json()
            self.assertEqual(res["result"]["flagged_sentences_total"], 3)
            page = (await self.client.get("/api/jobs/" + jid + "/diagnostics?limit=2")).json()
            self.assertEqual(page["next_cursor"], 2)

    async def test_strict_skip_propagates_to_legacy_clients(self):
        failure = dict(
            status="review_required",
            issues=["weights unavailable"],
            word_count=22,
            strict_9b_skip_reason="weights unavailable",
            mesmer_after=score(0.97),
        )
        with patch.object(bridge, "run_engine_action", return_value=dict(failure, text=SOURCE)):
            single = await bridge.exec_humanize_text(SOURCE)
        self.assertEqual(single["strict_9b_skip_reason"], "weights unavailable")
        with patch.object(
            bridge,
            "run_engine_action",
            return_value=dict(
                status="review_required", items=[dict(failure, id="one", humanized_text=SOURCE)]
            ),
        ):
            batch = await bridge.exec_humanize_batch([dict(id="one", text=SOURCE)])
        self.assertEqual(batch["items"][0]["strict_9b_skip_reason"], "weights unavailable")
        self.assertEqual(batch["summary"]["passed_target_count"], 0)

    async def test_cancel_running_keeps_gpu(self):
        started, release = threading.Event(), threading.Event()

        def work(req, mgr):
            started.set()
            release.wait(2)
            return {}

        with (
            patch.dict(sw.ACTIONS, detect_text=work),
            patch.object(jobs, "gpu_file", contextlib.nullcontext),
            patch.object(bridge.GPU_MANAGER, "stop_all_sync"),
        ):
            first = await self.client.post("/api/jobs", json=dict(operation="analyze", text=SOURCE))
            jid = first.json()["job_id"]
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                await self.client.post("/api/jobs/" + jid + "/cancel")
                await asyncio.sleep(0.02)
                self.assertTrue(bridge.GPU_LOCK.locked())
            finally:
                release.set()
                await jobs.JOBS[jid]["task"]
            self.assertEqual(jobs.JOBS[jid]["status"], "cancelled")
            self.assertFalse(bridge.GPU_LOCK.locked())

    async def test_timeout_holds_gpu(self):
        started = threading.Event()
        finish = threading.Event()

        def work(req, mgr):
            started.set()
            finish.wait(1)
            return {}

        with (
            patch.dict(sw.ACTIONS, detect_text=work),
            patch.object(jobs, "gpu_file", contextlib.nullcontext),
            patch.object(bridge.GPU_MANAGER, "stop_all_sync"),
        ):
            task = asyncio.create_task(bridge.run_engine_action("detect_text", dict(text="x"), 0.02))
            await asyncio.to_thread(started.wait, 1)
            await asyncio.sleep(0.06)
            self.assertTrue(bridge.GPU_LOCK.locked())
            finish.set()
            with self.assertRaises(RuntimeError):
                await task
            self.assertFalse(bridge.GPU_LOCK.locked())
