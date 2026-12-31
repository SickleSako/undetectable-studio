const defaults = {
  model:"humanizer-12b", level:"default", theme:"dark", size:16, ctx:4096,
  primary:"4b", detectors:["4b"], strict:false, best:2, seed:42, folder:"",
  retention:60, private:false, quotes:true, citations:true, works:true,
  assignmentSafe:false, flaggedOnly:false, consensusGate:false, crossModelEscalation:false
};
export const bounds = {size:[13,24],ctx:[512,131072],best:[1,6],seed:[0,2147483647],retention:[1,500]};
const choices = {
  theme:["dark","light","contrast"], model:["humanizer-12b","smaug-humanizer-12b"],
  level:["default","high_school","college","professional"], primary:["4b","9b","desklib"]
};
function valid(key, value) {
  if (bounds[key]) return Number.isSafeInteger(value) && value >= bounds[key][0] && value <= bounds[key][1];
  if (choices[key]) return choices[key].includes(value);
  if (key === "detectors") return Array.isArray(value) && value.every(id => choices.primary.includes(id));
  return typeof value === typeof defaults[key];
}
export function read(key, fallback) {
  try { return JSON.parse(globalThis.localStorage?.getItem(key) ?? "null") ?? fallback; }
  catch { return fallback; }
}
export function persist(key, value) {
  try { globalThis.localStorage?.setItem(key, JSON.stringify(value)); return true; }
  catch { return false; }
}
const saved = read("studio.preferences.v2", {});
const prefs = Object.fromEntries(Object.entries(defaults).map(([key, fallback]) =>
  [key, valid(key,saved[key]) ? saved[key] : fallback]));
const blank = {title:"Untitled document", source:"", draft:"", score:null, review:null, stale:false,
  terms:[], budget:{word_count_mode:"flexible"}};
export const state = {
  prefs, doc:Object.freeze({...blank, docRev:1}), job:null, registry:null,
  status:null, bridge:null, server:null, agents:[], ready:false
};
const subscribers = new Map();
export function watch(topic, fn) {
  if (!subscribers.has(topic)) subscribers.set(topic, new Set());
  subscribers.get(topic).add(fn);
  return () => subscribers.get(topic).delete(fn);
}
export function emit(topic) {
  for (const fn of subscribers.get(topic) ?? []) {
    try { fn(state); } catch (err) { globalThis.reportError?.(err); }
  }
}
export function prefer(key, value) {
  if (!Object.hasOwn(defaults,key) || !valid(key,value)) throw Error("Invalid setting for " + key);
  state.prefs = {...state.prefs, [key]:value};
  emit("prefs");
  if (!persist("studio.preferences.v2", state.prefs)) throw Error("Could not persist preferences.");
}
const past = [], future = [];
let typing = "", lastInput = 0;
export const canUndo = () => !!past.length;
export const canRedo = () => !!future.length;
function publish(next) {
  state.doc = Object.freeze({...next, docRev:state.doc.docRev + 1});
  emit("doc");
}
export function replaceDocument(patch = {}) {
  past.length = future.length = 0;
  typing = "";
  publish({...blank, ...patch});
}
export function change(patch, field = "") {
  const doc = state.doc;
  if (!field || field !== typing || Date.now() - lastInput > 750) {
    past.push(doc);
    if (past.length > 60) past.shift();
  }
  typing = field;
  lastInput = Date.now();
  future.length = 0;
  const next = {...doc, ...patch};
  if (("source" in patch || "draft" in patch) && !("score" in patch)) {
    next.stale = !!next.draft && (doc.stale || !!doc.score || !!doc.review);
    next.score = next.review = null;
  }
  publish(next);
}
export function undo(redo = false) {
  const [from,to] = redo ? [future,past] : [past,future];
  if (!from.length) return;
  typing = "";
  to.push(state.doc);
  publish(from.pop());
}
export function wordCount(text) {
  const cjk = /[぀-ヿ㐀-䶿一-鿿豈-﫿가-힯]/gu;
  return (text.match(cjk)?.length ?? 0) +
    text.replace(cjk, " ").split(/\s+/u).filter(t => /[\p{L}\p{N}]/u.test(t)).length;
}
export function detectionOptions() {
  const {primary,detectors} = state.prefs;
  return {detector_model:primary, detectors:[...new Set([primary,...detectors])]};
}
export function options(strict = state.prefs.strict) {
  const p = state.prefs;
  return {...detectionOptions(), model_id:p.model, reading_level:p.level, ctx_size:p.ctx,
    seed:p.seed, best_of:p.best, strict_preservation:true, preserve_quotes:p.quotes,
    preserve_citations:p.citations, verify_strict:strict,
    assignment_safe:p.assignmentSafe, rewrite_scope:p.flaggedOnly ? "flagged_only" : "all",
    consensus_gate:p.consensusGate, cross_model_escalation:p.crossModelEscalation,
    acceptance_policy:strict ? "require_strict" : "primary_only"};
}
