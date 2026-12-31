"""Model-independent selection and immutable, whole-document reroll transactions."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import replace
from time import perf_counter
from statistics import mean

import humanize_text as HT
from humanizer import hz_text as T
import model_registry as models
from validation import Budget, differences, mask
from judge import evaluate_candidate
from ranking import Candidate, candidate_rank
from document_analysis import insufficient, statistics_for


def hp(score):
    return (score or {}).get("probs", {}).get("human")


def judge_options(unit, text, req):
    # Isolated labels and short slide bullets have too little context for a lexical gate.
    # Keep their measured score, and honor explicit thresholds and assignment checks.
    if not req.get("assignment_safe") and "min_meaning_score" not in req:
        words = text.split()
        label = (len(words) == 1 and text.isalpha() and len(unit.text.split()) < 30) or (
            len(unit.text.split()) <= 3 and len(words) <= 2 and all(w.isalpha() for w in words)
        )
        bullet = unit.kind in ("bullet", "title") and len(words) <= 8 and not text.endswith((".", "!", "?"))
        if label or bullet:
            return dict(req, min_meaning_score=0)
    return req


def evaluate(unit, text, check, meta, det, req, budget, round_index):
    score = det.analyze(text) if det and text.strip() else {}
    issues = [f"{k}: {v!r}" for k, v in differences(unit.text, text, req).items()]
    issues.extend(
        i for i in check.issues if i in ("empty", "truncated", "language", "leaked_placeholder", "repeated")
    )
    if budget:
        issues.extend(budget.issues(T.count_words(text)))
    if not budget or not (budget.high is not None or budget.low or budget.target):
        issues.extend(i for i in check.issues if i in ("too_short", "too_long"))
    if det and hp(score) is None:
        issues.append("insufficient_text")
    judge = evaluate_candidate(unit.text, text, judge_options(unit, text, req))
    if judge["verdict"] == "reject":
        issues.extend("judge_" + r for r in judge["reasons"] if r != "ai_tells")
    fluency, _ = T.fluency_penalty(text, draft=unit.text)
    return Candidate(
        text,
        hp(score),
        score.get("probs", {}).get("ai"),
        score.get("verdict"),
        T.count_words(text) - T.count_words(unit.text),
        tuple(issues),
        fluency,
        check.copy,
        meta.get("tps", 0),
        round_index,
        judge["meaning_score"],
        judge["ai_tell_count"],
        judge["verdict"],
        tuple(judge["reasons"]),
    )


def evaluate_draw(unit, sample, clean_output, det, req, budget, index):
    out, check, meta = sample
    cleaned = clean_output(unit, out) if clean_output else out
    if cleaned != out:
        check = T.check(
            unit.text,
            cleaned,
            truncated=check.truncated,
            max_copy=req.get("max_copy", 0.5),
            check_quotes=req.get("preserve_quotes", True),
            check_citations=req.get("preserve_citations", True),
            leaked_placeholders=[i for i in check.issues if i == "leaked_placeholder"],
        )
    return evaluate(unit, cleaned, check, meta, det, req, budget, index)


def choose(unit, pool, target):
    best = max(pool, key=lambda c: c.rank(target))
    if not best.issues and best.judge_verdict != "reject":
        return best
    return Candidate(
        unit.text, None, None, None, 0, tuple(dict.fromkeys(i for c in pool for i in c.issues)), copy_rate=1
    )


def piece_stats(unit, c, req):
    diff = differences(unit.text, c.text, req)
    judge = evaluate_candidate(unit.text, c.text, judge_options(unit, c.text, req))
    stats = dict(
        judge=judge,
        preserved_human=c.preserved_human,
        id=unit.id,
        line=unit.line,
        kind=unit.kind,
        words_in=T.count_words(unit.text),
        words_out=T.count_words(c.text),
        copy_rate=c.copy_rate,
        mesmer_human=c.human_prob,
        fluency_penalty=c.fluency,
        tps=c.tps,
        issues=list(c.issues),
        rerolled=c.round > 0,
        preservation_ok=not c.issues,
        status="review_required" if c.issues else "preserved_human" if c.preserved_human else "ok",
    )
    for name in ("numbers", "quotes", "urls", "citations", "locked_terms"):
        for key in ("missing_" + name, "added_" + name):
            stats[key] = diff.get(key, [])
    return stats


def keys(req):
    requested = req.get("detectors") or []
    if not isinstance(requested, list) or any(not isinstance(k, str) for k in requested):
        raise ValueError("detectors must be a list")
    primary = req.get("detector_model") or req.get("detector") or (requested or ["4b"])[0]
    return list(dict.fromkeys([primary, *requested]))


@contextmanager
def detector(req, ctx, key):
    import studio_worker as sw

    det, device, _, _ = sw._load_mesmer_ctx(
        req.get("detector_device", "auto"), bool(req.get("server_url") or req.get("server_running")), key, ctx
    )
    try:
        yield det, device
    finally:
        sw._release_mesmer_ctx(det, ctx)


def analyze(text, req, ctx, initial=None):
    results = dict(initial or {})
    for key in keys(req):
        if key in results:
            continue
        try:
            with detector(req, ctx, key) as (det, dev):
                results[key] = dict(det.analyze(text), device=dev)
        except (FileNotFoundError, ImportError) as exc:
            results[key] = insufficient("unavailable", str(exc))
    return results


class GenerationSession:
    """Own at most one ephemeral server. Never stop an external or bridge-owned process."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.proc = self.url = self.model_id = None
        self.external = False

    def acquire(self, req):
        import studio_worker as sw

        if self.model_id != req["model_id"]:
            self.close()
            self.url, self.proc, reused = sw._acquire_server(
                req.get("server_url"), int(req.get("ctx_size", 4096)), self.ctx, req["model_id"]
            )
            self.external = reused and (self.ctx is None or not getattr(self.ctx, "llama_managed", True))
            self.model_id = req["model_id"]
        return self.url

    def close(self):
        import studio_worker as sw

        if self.proc is not None:
            sw._stop_ephemeral(self.proc, self.ctx)
        self.proc = self.model_id = self.url = None


def draw(units, req, ctx, budgets, round_index, session=None):
    import studio_worker as sw

    if not units:
        return {}
    count = max(1, min(6, int(req.get("best_of", 2))))
    slots = HT.parallel_slots(int(req.get("ctx_size", 4096)))
    workers = min(count, slots, max(1, int(req.get("max_parallel", 2))))
    generated = {}
    with ExitStack() as stack:
        if session is None:
            session = GenerationSession(ctx)
            if not req.get("keep_server"):
                stack.callback(session.close)
        url = session.acquire(req)
        if req.get("keep_server") and session.proc is not None:
            req["server_url"] = url
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=workers)) if workers > 1 else None
        for idx, u in enumerate(units):
            def generate(n):
                return HT.complete_piece(
                    url,
                    u.text,
                    seed=int(req.get("seed", 42)) + round_index * 50021 + n * 10007 + u.id * 131,
                    retries=min(3, max(0, int(req.get("retries", 3)))),
                    max_copy=req.get("max_copy", 0.5),
                    preserve_quotes=req.get("preserve_quotes", True),
                    preserve_citations=req.get("preserve_citations", True),
                    clean_punctuation=req.get("clean_punctuation", True),
                    sampling_override=HT.sampling_for_candidate(n, round_index),
                    options=req,
                    budget=budgets[u.id],
                    context=req.get("_context"),
                )

            pending = []
            for n in range(count):
                sw.emit_progress(
                    "rerolling" if round_index else "generating",
                    10 + 65 * (idx + n / count) / len(units),
                    f"Section {idx + 1}/{len(units)}, candidate {n + 1}/{count}",
                    ctx,
                )
                pending.append(pool.submit(generate, n) if pool else generate(n))
            generated[u.id] = [task.result() for task in pending] if pool else pending
    return generated


def installed(key):
    return any(m["id"] == key and m["installed"] for m in models.registry()["detectors"])


def alternate_model(key):
    other = "humanizer-12b" if key == models.SMAUG else models.SMAUG
    return next((m["id"] for m in models.registry()["humanizers"]
                 if m["id"] == other and m["installed"]), None)


def preflight(source, final, req, words_before, words_after, pieces, rewritten, budget, detectors, target, escalated):
    diff = differences(source, final, req)
    judge = evaluate_candidate(source, final, req)
    scores = {k: hp(v) for k, v in detectors.items() if v.get("status") != "unavailable"}
    enabled = bool(req.get("consensus_gate"))
    passed = all(p is not None and p >= target for p in scores.values())
    return dict(
        words_before=words_before, words_after=words_after, word_delta=words_after - words_before,
        budget_ok=not budget.issues(words_after), preservation_ok=not diff,
        **{name + "_ok": not any(prefix + name in diff for prefix in ("added_", "missing_"))
           for name in ("citations", "numbers", "quotes", "urls")},
        entities_ok=not judge["missing_entities"], meaning_score=judge["meaning_score"],
        ai_tell_count=judge["ai_tell_count"], judge_verdict=judge["verdict"],
        sections_total=len(pieces), sections_rewritten=rewritten,
        sections_preserved_human=sum(p["preserved_human"] for p in pieces),
        escalated_model_id=escalated,
        detector_consensus=dict(enabled=enabled, passed=passed, scores=scores),
    )


@contextmanager
def maybe_detector(req, ctx, key, verify):
    if verify:
        with detector(req, ctx, key) as pair:
            yield pair
    else:
        yield None, None


def rewrite(req, ctx, source, units, render, *, body=None, limits=None, baseline=None, clean_output=None):
    """Generate against original units, stage the entire document and commit one snapshot."""
    import studio_worker as sw

    started = perf_counter()
    req = dict(req)
    scope = req.get("rewrite_scope", "all")
    if scope not in ("all", "flagged_only"):
        raise ValueError("Invalid rewrite_scope")
    for field in ("assignment_safe", "consensus_gate", "cross_model_escalation"):
        if field in req and not isinstance(req[field], bool):
            raise ValueError(f"{field} must be boolean")
    if "min_meaning_score" in req and not 0 <= float(req["min_meaning_score"]) <= 1:
        raise ValueError("min_meaning_score must be between 0 and 1")
    target = float(req.get("target_human_prob", req.get("reroll_threshold", 0.82)))
    if not 0 <= target <= 1 or req.get("acceptance_policy", "primary_only") not in (
        "primary_only",
        "require_strict",
    ):
        raise ValueError("Invalid threshold or acceptance policy")
    verify = req.get("mode", "humanize_verify") == "humanize_verify"
    strict = req.get("acceptance_policy") == "require_strict"
    verify = verify or strict or req.get("consensus_gate", False)
    check9 = strict or req.get("verify_strict") or req.get("strict_9b")
    key = keys(req)[0]
    has_desklib = installed("desklib")
    if req.get("consensus_gate") and has_desklib:
        req["detectors"] = list(dict.fromkeys([*keys(req), "desklib"]))
    budget = Budget.parse(req)
    orig = {u.id: u.text for u in units}
    sizes = [T.count_words(u.text) for u in units]
    floors = [sum(T.count_words(x) for x in mask(u.text, req)[1].values()) for u in units]
    body_mode = req.get("count_scope") == "body_only"

    def count(text, values):
        if not body_mode:
            return T.count_words(text)
        if body:
            return T.count_words(body(values))
        return sum(T.count_words(v) for v in values.values())

    words_before = count(source, orig)
    fixed = max(0, words_before - sum(sizes))

    def document_issues(text, values):
        diff = differences(source, text, req)
        return [f"{k}: {v!r}" for k, v in diff.items()] + budget.issues(count(text, values))

    def allocate(active, values):
        ids = {u.id for u in active}
        reserved = fixed + sum(T.count_words(v) for k, v in values.items() if k not in ids)
        sizes_left = [n for u, n in zip(units, sizes) if u.id in ids]
        protected = [n for u, n in zip(units, floors) if u.id in ids]
        split = budget.allocate(sizes_left, reserved, protected)
        result = {}
        for u, b in zip(active, split):
            cap = (limits or {}).get(u.id)
            if cap is not None:
                b = replace(b, high=min(cap, b.high) if b.high is not None else cap)
            result[u.id] = b
        return result

    rounds = min(4, max(0, int(req.get("max_rerolls", 2)))) if verify and req.get("auto_reroll", True) else 0
    selected = {}
    previews = {}
    before = baseline
    after = baseline
    final = source
    active = units
    values = orig
    committed_issues = budget.issues(words_before)
    committed_rank = candidate_rank(committed_issues, hp(after), target) if baseline is not None else None
    tps = []
    attempted = improved = ran = 0
    dev = escalated = None
    if verify and scope == "flagged_only" and units:
        allocated = allocate(units, orig)
        active = []
        with detector(req, ctx, key) as (primary, dev):
            before = after = baseline if baseline is not None else primary.analyze(source)
            for u in units:
                score = before if u.text == source else primary.analyze(u.text)
                prob = hp(score)
                if prob is None or prob < target or allocated[u.id].issues(T.count_words(u.text)):
                    active.append(u)
                else:
                    selected[u.id] = Candidate(
                        u.text, prob, score.get("probs", {}).get("ai"), score.get("verdict"),
                        0, (), copy_rate=1, preserved_human=True,
                    )
        if not active and (committed_issues or hp(before) is None or hp(before) < target):
            weakest = sorted(units, key=lambda u: selected[u.id].human_prob)[:2]
            active = [u for u in units if u in weakest]
            for u in active:
                selected.pop(u.id)
    if active:
        req["model_id"] = models.resolve(req.get("model_id"))["id"]
    primary_model = req.get("model_id")
    fast = req.get("fast_filter_detector", "auto")
    use_filter = has_desklib and (fast == "desklib" or (fast == "auto" and rounds > 0))
    resident_key = "desklib" if verify and active and (key == "desklib" or use_filter) else None
    session = GenerationSession(ctx)
    resident = None
    with ExitStack() as resources:
        if not req.get("keep_server"):
            resources.callback(session.close)
        filters = resources.enter_context(ExitStack())
        for index in range(rounds + 1):
            if not active:
                break
            ran = index
            if index:
                attempted += len(active)
            budgets = allocate(active, values)
            if (
                index == 2 and req.get("cross_model_escalation")
                and not (session.external or req.get("keep_server") or req.get("server_url"))
                and any(u.id not in selected or (selected[u.id].human_prob or 0) < target for u in active)
            ):
                escalated = alternate_model(req["model_id"])
                if escalated:
                    # Release the old filter before switching GPU models.
                    filters.close()
                    resident = None
                    req = dict(req, model_id=escalated)
            draws = draw(active, req, ctx, budgets, index, session)
            if not resident_key and not req.get("keep_server"):
                session.close()
            if resident_key and resident is None:
                try:
                    resident = filters.enter_context(detector(req, ctx, resident_key))
                except (FileNotFoundError, ImportError):
                    if resident_key == key:
                        raise
                    resident_key = None
                    if not req.get("keep_server"):
                        session.close()
            sw.emit_progress("selecting", 82, "Validating and scoring candidates", ctx)
            with (nullcontext(resident) if resident else maybe_detector(req, ctx, key, verify)) as (det, dev):
                if det and resident_key in (None, key) and not index and before is None and req.get("score_before", True):
                    before = det.analyze(source)
                if not index and baseline is not None and resident_key and resident_key != key:
                    committed_rank = candidate_rank(committed_issues, hp(det.analyze(source)), target)
                proposal = selected.copy()
                for u in active:
                    pool = [
                        evaluate_draw(u, sample, clean_output, det, req, budgets[u.id], index)
                        for sample in draws[u.id]
                    ]
                    tps.extend(c.tps for c in pool if c.tps)
                    if req.get("candidates_preview") and (u.id in previews or len(previews) < 20):
                        previews.setdefault(u.id, []).extend(pool)
                    if (
                        u.id in selected
                        # A locally strong piece can still break the rendered document.
                        and not committed_issues
                        and not selected[u.id].preserved_human
                        and not selected[u.id].issues
                        and not budgets[u.id].issues(T.count_words(selected[u.id].text))
                    ):
                        pool.append(selected[u.id])
                    chosen = choose(u, pool, target)
                    if chosen.issues and det:
                        original_score = det.analyze(u.text)
                        chosen = replace(
                            chosen,
                            human_prob=hp(original_score),
                            ai_prob=original_score.get("probs", {}).get("ai"),
                            verdict=original_score.get("verdict"),
                        )
                    proposal[u.id] = chosen
                proposed = {i: c.text for i, c in proposal.items()}
                staged = render(proposed)
                if all(c.issues for c in proposal.values()):
                    staged = source
                score = det.analyze(staged) if det else None
                staged_issues = document_issues(staged, proposed)
                chunk_issues = [x for c in proposal.values() for x in c.issues]
                rank = candidate_rank(chunk_issues + staged_issues, hp(score), target)
                if committed_rank is not None and rank <= committed_rank:
                    continue
                committed_rank, committed_issues = rank, staged_issues
                if index:
                    improved += sum(c.round == index for c in proposal.values())
                selected, values, final, after = proposal, proposed, staged, score
            active = [u for u in units if selected[u.id].issues or (selected[u.id].human_prob or 0) < target]
            if staged_issues and not active:
                active = [u for u in units if not selected[u.id].preserved_human]
            if not active and (hp(after) or 0) < target:
                eligible = [u for u in units if not selected[u.id].preserved_human]
                active = sorted(eligible or units, key=lambda u: selected[u.id].human_prob or 0)[:2]
                active.sort(key=lambda u: units.index(u))
            if (
                hp(after) is not None and hp(after) >= target
                and not (chunk_issues or staged_issues)
                and not (req.get("cross_model_escalation") and active)
            ):
                break
    issues = [f"section {i}: {x}" for i, c in selected.items() for x in c.issues]
    n = words_before if final == source else count(final, values)
    if committed_issues:
        issues.extend(committed_issues)
        if final != source:
            final = source
            values = orig
            selected = {}
            after = before
            n = words_before
    primary_rescore = resident_key is not None and resident_key != key
    # If requested as a second opinion, reuse the resident filter's exact committed document score.
    cached = {}
    if primary_rescore and resident_key in keys(req) and selected and after is not None and after is not before:
        cached[resident_key] = dict(after, device=dev)
    if verify and (after is None or primary_rescore):
        with detector(req, ctx, key) as (det, dev):
            if before is None and req.get("score_before", True):
                before = det.analyze(source)
            after = before if final == source and before is not None else det.analyze(final)
            if primary_rescore:
                for i, c in selected.items():
                    if not c.preserved_human:
                        score = after if c.text == final else det.analyze(c.text)
                        selected[i] = replace(c, human_prob=hp(score), ai_prob=score["probs"].get("ai"),
                                              verdict=score.get("verdict"))
                if baseline is not None and candidate_rank(issues, hp(after), target) <= candidate_rank(
                    budget.issues(words_before), hp(baseline), target
                ):
                    final, values, after, selected = source, orig, baseline, {}
                    n = words_before
                    cached.clear()
    detectors = analyze(final, req, ctx, {key: dict(after, device=dev), **cached}) if verify else {}
    strict_score = reason = None
    if check9:
        sw.emit_progress("strict_9b", 95, "Checking strict acceptance", ctx)
        if "9b" not in detectors and not sw._has_mesmer_9b():
            reason = "Mesmer 9B weights unavailable"
        else:
            if "9b" not in detectors:
                detectors.update(analyze(final, dict(req, detectors=[], detector_model="9b"), ctx))
            strict_score = detectors["9b"]
            if hp(strict_score) is None:
                reason = strict_score.get("reason") or "insufficient_text"
    if strict and (reason or hp(strict_score) is None or hp(strict_score) < target):
        issues.append(reason or "strict_9b_below_target")
    if verify and (hp(after) is None or hp(after) < target):
        issues.append("primary_below_target" if hp(after) is not None else "insufficient_text")
    if strict and issues:
        issues = list(dict.fromkeys(issues))
    pieces = [
        piece_stats(u, selected.get(u.id, Candidate(u.text, None, None, None, 0, (), copy_rate=1)), req)
        for u in units
    ]
    card = preflight(source, final, req, words_before, n, pieces,
                     sum(values[i] != orig[i] for i in orig), budget, detectors, target, escalated)
    if req.get("consensus_gate") and not card["detector_consensus"]["passed"]:
        issues.append("consensus_below_target")
    result = dict(
        status="review_required" if issues else "ok",
        issues=issues,
        word_count=n,
        original_text=source,
        text=final,
        pieces=pieces,
        model_id=primary_model,
        escalated_model_id=escalated,
        preflight=card,
        mesmer_before=before,
        mesmer_after=after,
        mesmer_after_strict_9b=strict_score,
        strict_9b_device_used=(strict_score or {}).get("device"),
        strict_9b_skip_reason=reason,
        detectors=detectors,
        statistics=statistics_for(final),
        detector_device_used=dev,
        detector_model_used=key if verify else None,
        rerolled_chunks=attempted,
        rerolled_improved=improved,
        reroll_rounds=ran,
        avg_tps=round(mean(tps), 1) if tps else 0,
        seconds=round(perf_counter() - started, 2),
    )
    if req.get("candidates_preview"):
        result["candidates_preview"] = [
            dict(
                id=i,
                candidates=[
                    c.preview() for c in sorted(pool, key=lambda c: c.rank(target), reverse=True)[:6]
                ],
            )
            for i, pool in list(previews.items())[:20]
        ]
    return result, values
