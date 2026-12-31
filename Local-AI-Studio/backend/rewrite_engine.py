"""Model-independent selection and immutable, whole-document reroll transactions."""

from contextlib import contextmanager
from dataclasses import replace
from time import perf_counter
from statistics import mean

import humanize_text as HT
from humanizer import hz_text as T
import model_registry as models
from validation import Budget, differences, mask
from ranking import Candidate, candidate_rank
from document_analysis import insufficient, statistics_for


def hp(score):
    return (score or {}).get("probs", {}).get("human")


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
    )


def choose(unit, pool, target):
    best = max(pool, key=lambda c: c.rank(target))
    if not best.issues:
        return best
    return Candidate(
        unit.text, None, None, None, 0, tuple(dict.fromkeys(i for c in pool for i in c.issues)), copy_rate=1
    )


def piece_stats(unit, c, req):
    diff = differences(unit.text, c.text, req)
    stats = dict(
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
        status="review_required" if c.issues else "ok",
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


def draw(units, req, ctx, budgets, round_index):
    import studio_worker as sw

    if not units:
        return {}
    count = max(1, min(6, int(req.get("best_of", 2))))
    url, proc, _ = sw._acquire_server(
        req.get("server_url"), int(req.get("ctx_size", 4096)), ctx, req["model_id"]
    )
    generated = {}
    try:
        for idx, u in enumerate(units):
            generated[u.id] = []
            for n in range(count):
                sw.emit_progress(
                    "rerolling" if round_index else "generating",
                    10 + 65 * (idx + n / count) / len(units),
                    f"Section {idx + 1}/{len(units)}, candidate {n + 1}/{count}",
                    ctx,
                )
                out, check, meta = HT.complete_piece(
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
                generated[u.id].append((out, check, meta))
    finally:
        if req.get("keep_server") and proc is not None:
            req["server_url"] = url
        if not req.get("keep_server"):
            sw._stop_ephemeral(proc, ctx)
    return generated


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
    if units:
        req["model_id"] = models.resolve(req.get("model_id"))["id"]
    target = float(req.get("target_human_prob", req.get("reroll_threshold", 0.82)))
    if not 0 <= target <= 1 or req.get("acceptance_policy", "primary_only") not in (
        "primary_only",
        "require_strict",
    ):
        raise ValueError("Invalid threshold or acceptance policy")
    verify = req.get("mode", "humanize_verify") == "humanize_verify"
    strict = req.get("acceptance_policy") == "require_strict"
    verify = verify or strict
    check9 = strict or req.get("verify_strict") or req.get("strict_9b")
    key = keys(req)[0]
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

    fixed = max(0, count(source, orig) - sum(sizes))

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
    committed_issues = budget.issues(count(source, orig))
    committed_rank = candidate_rank(committed_issues, hp(after), target) if baseline is not None else None
    tps = []
    attempted = improved = ran = 0
    for index in range(rounds + 1):
        if index and not active:
            break
        ran = index
        if index:
            attempted += len(active)
        budgets = allocate(active, values)
        draws = draw(active, req, ctx, budgets, index)
        sw.emit_progress("selecting", 82, "Validating and scoring candidates", ctx)
        with maybe_detector(req, ctx, key, verify) as (det, dev):
            if det and not index and before is None and req.get("score_before", True):
                before = det.analyze(source)
            proposal = selected.copy()
            for u in active:
                pool = []
                for out, chk, meta in draws[u.id]:
                    if clean_output:
                        cleaned = clean_output(u, out)
                        if cleaned != out:
                            out = cleaned
                            chk = T.check(
                                u.text,
                                out,
                                truncated=chk.truncated,
                                max_copy=req.get("max_copy", 0.5),
                                check_quotes=req.get("preserve_quotes", True),
                                check_citations=req.get("preserve_citations", True),
                                leaked_placeholders=[i for i in chk.issues if i == "leaked_placeholder"],
                            )
                    pool.append(evaluate(u, out, chk, meta, det, req, budgets[u.id], index))
                tps.extend(c.tps for c in pool if c.tps)
                previews.setdefault(u.id, []).extend(pool)
                if (
                    u.id in selected
                    # A locally strong piece can still break the rendered document.
                    and not committed_issues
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
                        ai_prob=original_score["probs"]["ai"],
                        verdict=original_score["verdict"],
                    )
                proposal[u.id] = chosen
            proposed = {i: c.text for i, c in proposal.items()}
            staged = render(proposed)
            if any(c.issues for c in proposal.values()) and all(c.issues for c in proposal.values()):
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
            active = units
        if not active and (hp(after) or 0) < target:
            active = sorted(units, key=lambda u: selected[u.id].human_prob or 0)[:2]
            active.sort(key=lambda u: units.index(u))
        if hp(after) is not None and hp(after) >= target and not (chunk_issues or staged_issues):
            break
    issues = [f"section {i}: {x}" for i, c in selected.items() for x in c.issues]
    n = count(final, values)
    if committed_issues:
        issues.extend(committed_issues)
        if final != source:
            final = source
            values = orig
            selected = {}
            after = before
            n = count(source, values)
    if verify and after is None:
        with detector(req, ctx, key) as (det, dev):
            after = det.analyze(final)
    detectors = analyze(final, req, ctx, {key: dict(after, device=dev)}) if verify else {}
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
    pieces = [piece_stats(u, selected[u.id], req) for u in units if u.id in selected]
    result = dict(
        status="review_required" if issues else "ok",
        issues=issues,
        word_count=n,
        original_text=source,
        text=final,
        pieces=pieces,
        model_id=req.get("model_id"),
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
