import {$,all,button,el,ask,toast,lines,formatLabel,copyText} from "./dom.js";
import {state,watch,prefer,change,replaceDocument,undo,canUndo,canRedo,options,detectionOptions,wordCount} from "./store.js";
import {api,failure} from "./ipc.js";
import {run} from "./jobs.js";
import {saveVersion} from "./library.js";
import {budgetInfo,budgetFields} from "./budget.js";
import {renderAnalysis,showInspector} from "./analysis.js";

let worker, view = "edit", activeEditor = "source";
function renderDiff() {
  const {docRev:rev,source,draft} = state.doc;
  const root = $("diff");
  root.replaceChildren();
  if (view !== "diff") return;
  if (!source || !draft) { root.textContent = "Add source and draft text to compare versions."; return; }
  if (!worker) {
    worker = new Worker(new URL("../workers/diff.js",import.meta.url),{type:"module"});
    worker.addEventListener("message",({data}) => {
      if (state.doc.docRev !== data.rev || view !== "diff") return;
      const fragment = document.createDocumentFragment();
      fragment.append(el("small",data.changes ? "Added · Removed" : "No changes","legend"));
      for (const part of data.parts) fragment.append(part.kind === "same" ? part.text : el(part.kind,part.text));
      root.replaceChildren(fragment);
    });
    worker.addEventListener("error",() => {
      root.textContent = "Comparison is unavailable.";
      worker.terminate();
      worker = null;
      failure("Could not start comparison worker.");
    });
  }
  root.textContent = "Comparing…";
  worker.postMessage({rev,source,draft});
}
function overlay(name) {
  view = name;
  for (const tab of all("#overlays button")) {
    const panel = tab.getAttribute("aria-controls");
    tab.setAttribute("aria-selected",String(name === panel));
    tab.tabIndex = name === panel ? 0 : -1;
    $(panel).hidden = name !== panel;
  }
  renderDiff();
}
function pane(name) {
  document.querySelector(".editors").dataset.pane = name;
  for (const b of all("#pane-switch button")) b.setAttribute("aria-pressed",String(b.dataset.pane === name));
}
function render() {
  const doc = state.doc;
  for (const id of ["source","draft","title"]) if ($(id).value !== doc[id]) $(id).value = doc[id];
  $("revision").textContent = "v" + doc.docRev;
  $("undo").disabled = !canUndo();
  $("redo").disabled = !canRedo();
  $("copy").disabled = !doc.draft;
  $("export").disabled = $("snapshot").disabled = !(doc.source || doc.draft);
  $("stale").hidden = !doc.stale;
  $("edit").classList.toggle("empty",!doc.draft);
  const n = wordCount(doc.draft), sourceN = wordCount(doc.source);
  $("source-count").textContent = sourceN + " words";
  $("draft-count").textContent = n + " words";
  $("words").textContent = (doc.draft ? n : sourceN) + " words";
  const budget = budgetInfo(doc.budget,n);
  formatLabel($("budget"),budget.label);
  $("remaining").textContent = budget.note;
  $("remaining").classList.toggle("warn",!budget.pass);
  $("meter").hidden = doc.budget.word_count_mode === "flexible";
  $("meter").max = budget.limit || 1;
  $("meter").value = n;
  $("term-tags").replaceChildren(...doc.terms.map(term => {
    const tag = button(term + " ×",()=>change({terms:doc.terms.filter(t=>t !== term)}),"chip custom");
    tag.title = "Remove lock · " + term;
    return tag;
  }));
  renderAnalysis();
  if (!doc.score && view === "heat") overlay("edit");
  else renderDiff();
}
function splitReferences(text) {
  const match = state.prefs.works && /^(?:[ \t]*#{1,6})?[ \t]*(?:works cited|references|bibliography)[: \t]*\r?$/im.exec(text);
  const index = match ? text.slice(0,match.index).trimEnd().length : text.length;
  return [text.slice(0,index),text.slice(index)];
}
function runEditor(rewrite) {
  const doc = state.doc;
  const base = rewrite ? doc.source : doc.draft || doc.source;
  const [text,suffix] = splitReferences(base);
  if (!text.trim()) return toast(rewrite ? "Enter source text to rewrite." : "Enter text to analyze.");
  const policy = rewrite ? {...options(),...doc.budget,locked_terms:doc.terms} : detectionOptions();
  if (rewrite && suffix) {
    const reserved = wordCount(suffix);
    for (const key of ["target_words","min_words","max_words"]) {
      if (policy[key] != null) policy[key] = Math.max(0,policy[key]-reserved);
    }
    if (policy.target_words === 0 || policy.max_words === 0) return toast("The references leave no word allowance for the body.",true);
  }
  run({action:rewrite ? "humanize_text" : "detect_text",text,...policy},{
    result(data,late,id) {
      const result = {...data,excluded:!!suffix};
      const draft = rewrite ? data.text + suffix : base;
      const updated = {...doc,draft,score:result,review:rewrite ? result : doc.review,stale:false};
      if (!late) {
        change(updated);
        pane("draft");
        overlay("edit");
      }
      return saveVersion(rewrite ? "rewrite" : "scan",updated,result,late,id);
    }
  });
}
async function importText() {
  const rev = state.doc.docRev;
  const paths = await api.pick_documents();
  if (!paths.length) return;
  if (paths.length > 1) return toast("Choose one file in Studio. Use Queue for multiple files.");
  if (!/\.(docx|txt|md|markdown)$/i.test(paths[0])) return toast("Choose a DOCX, TXT or Markdown file.");
  const data = await api.extract_file_text({path:paths[0]});
  if (state.doc.docRev !== rev) return toast("Document changed. Import again to replace it.");
  if ((state.doc.source || state.doc.draft) && !await ask("Import plain text?","This replaces the current document. Use Queue to retain DOCX structure.")) return;
  if (state.doc.docRev !== rev) return toast("Document changed while importing.");
  replaceDocument({source:data.text.replace(/\r\n?/g,"\n"),title:data.name});
  pane("source");
  overlay("edit");
  $("source").focus();
}
async function save(kind) {
  $("save-dialog").close();
  const {draft,source,title} = state.doc;
  const text = draft || source;
  const name = title.replace(/\.(md|txt|docx|markdown)$/i,"").replace(/[<>:"/\\|?*\x00-\x1f]/g,"_") || "Document";
  const path = await api.pick_save_path({defaultName:name + "." + kind,kind});
  if (!path) return;
  const result = kind === "docx" ? await api.export_text_docx({text,outputPath:path}) :
    await api.export_text_file({path,content:text});
  toast("Saved " + result.output);
}
function bindEditor(id) {
  const node = $(id);
  node.addEventListener("focus",()=>{ activeEditor = id; });
  node.addEventListener("input",()=> change({[id]:node.value},id));
  node.addEventListener("keydown",e=>{
    if (!e.ctrlKey || e.altKey || e.isComposing) return;
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      if (!e.repeat && !state.job) runEditor(true);
    } else if (["z","y"].includes(e.key.toLowerCase())) {
      e.preventDefault();
      undo(e.shiftKey || e.key.toLowerCase() === "y");
    }
  });
}
export function initEditor() {
  const click = (id,fn) => $(id).addEventListener("click",fn);
  for (const id of ["source","draft"]) bindEditor(id);
  $("title").addEventListener("input",e=>change({title:e.target.value},"title"));
  click("rewrite",()=>runEditor(true));
  click("analyze",()=>runEditor(false));
  click("undo",()=>undo());
  click("redo",()=>undo(true));
  click("clear",async ()=>{
    if ((state.doc.source || state.doc.draft) && !await ask("Clear document?","Both editors, scores, locks and undo history will be reset.")) return;
    replaceDocument();
    pane("source"); overlay("edit"); $("source").focus();
  });
  click("paste",async ()=>{
    const rev = state.doc.docRev;
    const text = await navigator.clipboard.readText();
    if (rev !== state.doc.docRev) return toast("Editor changed. Paste again.");
    $("source").setRangeText(text);
    change({source:$("source").value});
    $("source").focus();
  });
  click("copy",()=>copyText(state.doc.draft));
  click("import",importText);
  click("export",()=>{
    $("save-note").textContent = (state.doc.draft ? "Draft" : "Source") + " · Plain text in a new file. " +
      (!$("stale").hidden || state.doc.review?.status === "review_required" || !budgetInfo(state.doc.budget,wordCount(state.doc.draft || state.doc.source)).pass ?
        "Review scores, preservation and word limits before sharing." : "");
    $("save-dialog").showModal();
  });
  for (const node of all("[data-save]")) node.addEventListener("click",()=>save(node.dataset.save));
  click("focus",()=>{
    const focused = document.body.classList.toggle("focused");
    $("focus").setAttribute("aria-pressed",String(focused));
    $("inspect-toggle").setAttribute("aria-expanded",String(!focused && !$("inspector").hidden));
  });
  click("close-inspector",()=>{ showInspector(false); $("inspect-toggle").focus(); });
  click("inspect-toggle",()=>showInspector($("inspector").hidden || document.body.classList.contains("focused")));
  const compact = matchMedia("(max-width: 1100px)");
  showInspector(!compact.matches);
  compact.addEventListener("change",()=>showInspector(!compact.matches));
  document.addEventListener("keydown",e=>{
    if (e.key !== "Escape" || document.querySelector("dialog[open]")) return;
    if (document.body.classList.contains("focused")) $("focus").click();
    else if (compact.matches && !$("inspector").hidden) $("close-inspector").click();
  });
  for (const b of all("#pane-switch button")) b.addEventListener("click",()=>pane(b.dataset.pane));
  const tabs = all("#overlays button");
  tabs.forEach((tab,i)=>{
    tab.addEventListener("click",()=>overlay(tab.getAttribute("aria-controls")));
    tab.addEventListener("keydown",e=>{
      const index = {ArrowLeft:(i+2)%3, ArrowRight:(i+1)%3, Home:0, End:2}[e.key];
      if (index == null) return;
      e.preventDefault(); tabs[index].click(); tabs[index].focus();
    });
  });
  click("protect",()=>{
    $("protections").hidden = !$("protections").hidden;
    $("protect").setAttribute("aria-expanded",String(!$("protections").hidden));
  });
  const protections = {quotes:"quotes",citations:"citations",works:"works",
    "assignment-safe":"assignmentSafe","flagged-only":"flaggedOnly"};
  function displayProtections() {
    for (const [id,key] of Object.entries(protections)) $(id).setAttribute("aria-pressed",String(state.prefs[key]));
  }
  watch("prefs",displayProtections);
  displayProtections();
  for (const [id,key] of Object.entries(protections)) {
    click(id,()=>{
      prefer(key,!state.prefs[key]);
      if (key === "works" && state.doc.score) change({score:null,stale:true,review:null});
      else if (["quotes","citations","works"].includes(key)) change({review:null});
    });
  }
  click("lock-phrase",()=>{
    const node = $(activeEditor), term = node.value.slice(node.selectionStart,node.selectionEnd).trim();
    if (!term) return toast("Select a phrase in Source or Draft first.");
    change({terms:[...new Set([...state.doc.terms,term])]});
  });
  click("terms",()=>{ $("custom").value = state.doc.terms.join("\n"); $("term-dialog").showModal(); });
  $("term-form").addEventListener("submit",e=>{
    e.preventDefault();
    change({terms:lines($("custom").value)});
    $("term-dialog").close();
  });
  const fields = budgetFields($("studio-budget"));
  click("budget",()=>{ fields.set(state.doc.budget); $("target-dialog").showModal(); });
  $("target-form").addEventListener("submit",e=>{
    e.preventDefault();
    const budget = fields.get();
    if (budget) { change({budget}); $("target-dialog").close(); }
  });
  watch("doc",render);
  document.addEventListener("navigate",()=>{
    if (document.body.dataset.page === "studio") { pane(state.doc.draft ? "draft" : "source"); overlay("edit"); }
  });
  render();
}
