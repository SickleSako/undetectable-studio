import {$, el, button, pct, human, pretty, toast} from "./dom.js";
import {state, wordCount, change, options, undo, canUndo} from "./store.js";
import {budgetInfo} from "./budget.js";
import {run} from "./jobs.js";

export const names = {"4b":"Mesmer 4B","9b":"Mesmer 9B",desklib:"Desklib Academic"};
// Python counts Unicode scalars. One pass builds boundaries for every highlight.
export function offsets(text) {
  const map = [0];
  for (const point of text) map.push(map.at(-1) + point.length);
  return map;
}
export function scores(data) {
  const result = {...data?.detectors};
  const primary = data?.detector_model_used;
  if (primary && (data.mesmer || data.mesmer_after)) result[primary] ??= data.mesmer ?? data.mesmer_after;
  if (data?.mesmer_after_strict_9b) result["9b"] = data.mesmer_after_strict_9b;
  return result;
}
export function issues(data) {
  const list = new Set(data?.issues ?? []);
  if (data?.strict_9b_skip_reason) list.add(data.strict_9b_skip_reason);
  for (const piece of data?.pieces ?? []) {
    for (const item of piece.issues ?? []) list.add(item);
    for (const [key,values] of Object.entries(piece)) {
      if (/^(added|missing)_/.test(key) && values?.length) list.add(pretty(key) + " · " + values.join(", "));
    }
    if (piece.preservation_ok === false || piece.status === "review_required") list.add("Review passage " + piece.id);
  }
  if (data?.status === "review_required" && !list.size) list.add("Review required");
  return [...list];
}
const patterns = {
  numbers: /(?<!\d)[+\-−]?(?:(?:USD|GBP|EUR|CAD|AUD|INR|[$€£¥₹])\s*)?(?:\d{1,3}(?:,\d{3})+|\d+|(?=\.\d))(?:\.\d+)?(?:[eE][+-]?\d+)?(?:[ \t]*(?:%|‰|°[FC]|(?:percent(?:age points?)?|dollars?|euros?|pounds?|USD|EUR|GBP|CAD|AUD|INR|kg|mg|g|mcg|µg|lbs?|oz|tons?|tonnes?|km\/h|mph|m\/s|km|cm|mm|m|mi|ft|inches|yards?|miles?|meters?|ml|l|liters?|gal|hrs?|hours?|minutes?|seconds?|ms|kwh|kw|mw|w|ghz|mhz|hz|kb|mb|gb|tb|million|billion|trillion)\b))?/gi,
  urls: /(?:https?:\/\/|www\.)[^\s<>"“”]+(?<![.,;:!?)])/gi,
  quotes: /"[^"\n]+"|“[^”\n]+”|‘[^’\n]+’|(?<!\w)'[^'\n]+'(?!\w)/g,
  citations: /\[[\d,; –-]+\]|\([^()\n]*(?:\b\d{4}[a-z]?|n\.d\.|[A-Z][\w'-]+(?: et al\.)?,? \d+)[^()\n]*\)/g
};
function protectedText(text) {
  const result = {};
  for (const [key,re] of Object.entries(patterns)) {
    if (state.prefs[key] !== false) result[key] = text.match(re) ?? [];
  }
  result.locked_terms = state.doc.terms.flatMap(term => Array(text.split(term).length-1).fill(term));
  return result;
}
function compare(source,draft) {
  const a = protectedText(source), b = protectedText(draft), result = [];
  for (const key of Object.keys(a)) {
    const counts = new Map();
    for (const t of a[key]) counts.set(t,(counts.get(t) ?? 0)+1);
    for (const t of b[key]) counts.set(t,(counts.get(t) ?? 0)-1);
    for (const [t,n] of counts) if (n) result.push((n > 0 ? "Missing " : "Added ") + pretty(key) + " · " + t + (Math.abs(n)>1 ? " ×" + Math.abs(n) : ""));
  }
  return result;
}
function detectorCard(id,score,data) {
  const card = el("details",null,"detector");
  const summary = el("summary"), name = el("div"), value = el("strong",pct(human(score)));
  const note = score?.status === "ok" ? pretty(score.verdict) + " · " + pct(human(score)) + " human" :
    score ? pretty(score.status) : data ? "Unavailable" : id === "9b" ? "Strict verification" : id === "desklib" ? "Academic DeBERTa" : "Sentence analysis";
  name.append(el("strong",names[id]), el("small",note));
  const meter = el("progress");
  meter.max = 1;
  meter.value = human(score) ?? 0;
  meter.setAttribute("aria-label", names[id] + " human probability");
  value.className = score?.status === "ok" ? score.verdict : "muted";
  summary.append(name,value,meter);
  card.append(summary);
  const p = score?.probs;
  card.append(el("p",score?.reason || (score?.status === "ok" ?
    "Human " + pct(p?.human) + " · AI " + pct(p?.ai) + " · AI-edited " + pct(p?.ai_edited) :
    "No score available. Choose detectors in Models.")));
  const before = data?.detector_model_used === id ? data.mesmer_before : null;
  if (before) card.append(el("p","Before · " + pct(human(before)) + " human"));
  return card;
}
export function preflightCard(check, compact = false) {
  const card = el("section",null,compact ? "preflight compact" : "preflight metric");
  const header = el("div",null,"row wrap");
  const [verdict,tone] = check.judge_verdict === "approve" ? ["Approved","good"] :
    check.judge_verdict === "reject" ? ["Rejected","error"] : ["Review","warn"];
  header.append(el("h3",compact ? "Judge" : "Judge & Preflight"),el("span",verdict,"verdict " + tone));
  const metrics = el("dl");
  function metric(label,value,cls) {
    const cell = el("div");
    cell.append(el("dt",label),el("dd",value,cls));
    metrics.append(cell);
  }
  metric("Meaning",pct(check.meaning_score));
  metric("AI tells",check.ai_tell_count);
  const kept = check.sections_preserved_human;
  if (compact) metric("Kept human",kept);
  else metric("Entities",check.entities_ok ? "Intact" : "Check",check.entities_ok ? "good" : "warn");
  card.append(header,metrics);
  if (!compact) {
    const sections = el("div",null,"section-count");
    sections.append(el("small","Sections"),check.sections_rewritten + "/" + check.sections_total + " rewritten" +
      (kept > 0 ? " · " + kept + " kept human" : ""));
    card.append(sections);
  }
  const consensus = check.detector_consensus;
  if (consensus?.enabled) card.append(el("small","Consensus: " + (consensus.passed ? "Passed" : "Review"),
    consensus.passed ? "good" : "warn"));
  const id = check.escalated_model_id;
  if (id && !compact) {
    const name = state.registry?.humanizers.find(model=>model.id === id)?.display_name ??
      (id === "smaug-humanizer-12b" ? "Smaug Humanizer 12B" : "Humanizer 12B");
    card.append(el("span","Escalated: " + name,"tag"));
  }
  return card;
}
function renderScores() {
  const {score,review,source,draft,budget,stale} = state.doc;
  const byModel = scores(score);
  $("scope").textContent = stale ? "Stale" : !score ? "No scan" : score.excluded ? "Body only" : "Draft";
  $("scores").replaceChildren(...["4b","desklib","9b"].map(id => detectorCard(id,byModel[id],score)));
  const stats = score?.statistics;
  const detail = el("section",null,"metric");
  detail.append(el("h3","Writing rhythm"), el("p",stats ?
    "Burstiness " + stats.burstiness.toFixed(2) + " · " + stats.avg_sentence_length.toFixed(1) + " words per sentence" :
    "Burstiness and sentence length appear after analysis."));
  const gate = el("details",null,"metric");
  const budgetState = budgetInfo(budget,wordCount(draft));
  const problems = [...new Set([...issues(review),...issues(score),...(source && draft ? compare(source,draft) : [])])];
  if (draft && !budgetState.pass) problems.push("Word budget · " + budgetState.note);
  const verified = review?.status === "ok" && !stale && draft;
  const label = problems.length ? "Review" : verified ? "Passed" : "Unchecked";
  const summary = el("summary","Preservation");
  summary.append(el("span",label,problems.length ? "warn" : verified ? "good" : "muted"));
  gate.append(summary,el("p","Word budget · " + budgetState.label + (draft ? " · " + (budgetState.pass ? "Pass" : "Fail") : "")));
  if (!verified && !problems.length) gate.append(el("p","Run Rewrite for a worker preservation check."));
  for (const issue of problems) gate.append(el("p",issue,"warn"));
  gate.open = !!problems.length;
  $("scores").append(detail,gate);
  const preflight = score?.preflight ?? review?.preflight;
  if (preflight && !stale && draft) $("scores").append(preflightCard(preflight));
}

let selected = null;
export function showInspector(show = true) {
  $("inspector").hidden = !show;
  $("inspect-toggle").setAttribute("aria-expanded",String(show));
  if (show) {
    document.body.classList.remove("focused");
    $("focus").setAttribute("aria-pressed","false");
  }
}
function pick(sentence,map,detector) {
  const {draft,docRev} = state.doc;
  const {start,end,p} = sentence;
  const original = draft.slice(map[start],map[end]);
  selected = {docRev,draft,start,end,original,current:original,p,detector,index:0,candidates:[]};
  showInspector();
  renderSentence();
  $("sentence").scrollIntoView({block:"nearest"});
  $("sentence").querySelector("button")?.focus({preventScroll:true});
}
function replace(text) {
  const s = selected, doc = state.doc;
  if (!s || s.docRev !== doc.docRev) return toast("Analyze the current draft again.");
  const map = offsets(doc.draft);
  if (doc.draft.slice(map[s.start],map[s.end]) !== s.current) return toast("The sentence has changed.");
  const draft = doc.draft.slice(0,map[s.start]) + text + doc.draft.slice(map[s.end]);
  change({draft});
  selected = {...s,docRev:state.doc.docRev,draft,current:text,p:null,end:s.start + Array.from(text).length,candidates:[],index:0};
  renderSentence();
}
function generate() {
  const s = selected, doc = state.doc;
  if (!s || state.job || doc.docRev !== s.docRev) return;
  const span = {start:s.start,end:s.end};
  run({...options(),action:"sentence_reroll",span,text:doc.draft,locked_terms:doc.terms,num_candidates:3},{
    result(data,late) {
      if (late || s !== selected || data.span.start !== s.start || data.span.end !== s.end || data.original_text !== s.current) {
        return toast("The selection changed. Alternatives were not applied.");
      }
      s.candidates = data.candidates;
      s.index = 0;
      s.issues = issues(data);
      s.scorer = data.detector_model_used;
      renderSentence();
      if (!s.candidates.length) toast("No alternatives returned.");
    }
  });
}
function renderSentence() {
  const root = $("sentence"), s = selected;
  root.replaceChildren();
  root.hidden = !s;
  if (!s) return;
  const delta = wordCount(s.current)-wordCount(s.original);
  const terms = Object.values(protectedText(s.current)).flat();
  root.append(el("h3","Sentence · " + names[s.detector]), el("small","Original"),el("p",s.original),
    el("small","Current · " + (delta>0?"+":"") + delta + " words"),el("p",s.current),
    el("p","Human " + pct(s.p?.[0]) + " · AI " + pct(s.p?.[1]) + " · Edited " + pct(s.p?.[2])),
    el("p","Protected · " + (terms.join(", ") || "None")));
  const controls = el("div",null,"row wrap");
  const generateButton = button("Regenerate (3×)",generate);
  generateButton.dataset.run = "";
  generateButton.disabled = !!state.job || !state.ready;
  const restore = button("Restore original",() => replace(s.original));
  restore.disabled = s.current === s.original;
  const step = button("Undo",() => undo());
  step.disabled = !canUndo();
  controls.append(generateButton,restore,button("Lock phrase",() => {
    change({terms:[...new Set([...state.doc.terms,s.current])]});
    toast("Sentence locked.");
  }),step);
  root.append(controls);
  const c = s.candidates[s.index];
  for (const issue of s.issues ?? []) root.append(el("p",issue,"warn"));
  if (!c) return;
  const nav = el("div",null,"row wrap");
  const cycle = delta => {
    s.index = (s.index + delta + s.candidates.length) % s.candidates.length;
    renderSentence();
    $("sentence").lastChild.children[delta === 1 ? 1 : 0].focus();
  };
  const accept = button("Accept",() => replace(c.text),"primary");
  accept.disabled = !c.preservation_ok || !c.text || compare(s.current,c.text).length > 0;
  nav.append(button("Previous",()=>cycle(-1)),button("Next",()=>cycle(1)),accept);
  root.append(el("h3","Alternative " + (s.index+1) + " / " + s.candidates.length),el("p",c.text),
    el("p",names[s.scorer] + " · " + pct(c.human_prob) + " human · " + pct(c.ai_prob) + " AI · Δ " + c.word_delta + " words"),
    el("p",[...c.issues,...compare(s.current,c.text)].join(" · ") || (c.preservation_ok ? "Protected content intact" : "Preservation failed"),accept.disabled ? "warn" : ""),nav);
}
export function renderAnalysis() {
  const {score,draft,docRev} = state.doc;
  if (selected && selected.docRev !== docRev) {
    if (selected.draft === draft) selected.docRev = docRev;
    else selected = null;
  }
  renderScores();
  renderSentence();
  const heat = $("heat"), flags = $("flagged"), available = scores(score);
  const detector = [score?.detector_model_used,"4b","9b"].find(id => available[id]?.status === "ok" && available[id]?.sentences?.length);
  const sentences = available[detector]?.sentences ?? [];
  heat.replaceChildren();
  flags.replaceChildren(el("h3","Flagged sentences"));
  if (!sentences.length) {
    const hint = score ? "No sentence scores available. Select a Mesmer detector." : "Analyze text to inspect individual sentences.";
    heat.textContent = hint;
    flags.append(el("p",hint));
    return;
  }
  const map = offsets(draft);
  let cursor = 0;
  heat.append(el("small",names[detector] + " · Select a sentence to see alternatives.","legend"));
  for (const s of sentences) {
    const a = map[s.start], b = map[s.end];
    if (a == null || b == null || b <= a || a < cursor) continue;
    const text = draft.slice(a,b);
    const select = () => pick(s,map,detector);
    const mark = button(text,select,"highlight " + s.label);
    mark.title = pretty(s.label) + " · " + pct(s.p?.[0]) + " human";
    mark.setAttribute("aria-label",mark.title + " · " + text);
    heat.append(draft.slice(cursor,a),mark);
    if (s.label !== "human") flags.append(button(mark.title + " · " + text,select,"flag"));
    cursor = b;
  }
  heat.append(draft.slice(cursor));
  if (flags.children.length === 1) flags.append(el("p","No sentences flagged by " + names[detector] + "."));
}
