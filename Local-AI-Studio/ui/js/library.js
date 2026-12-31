import {state, replaceDocument, prefer, wordCount} from "./store.js";
import {$,el,button,ask,navigate,toast,uuid,pct,human,pretty} from "./dom.js";
import {api,failure} from "./ipc.js";

let entries = [], writes = Promise.resolve();
const unsaved = new Map();
const kindOf = entry => ({text:"rewrite",detect:"scan",doc:"batch"})[entry.kind] ?? entry.kind ?? "rewrite";
const titleOf = entry => entry.title || pretty(kindOf(entry));
export function restore(entry) {
  const snapshot = unsaved.get(entry.id) ?? entry;
  const source = snapshot.full_original ?? snapshot.full_output ?? "";
  const draft = snapshot.full_output ?? (kindOf(entry) === "scan" ? source : "");
  replaceDocument({source,draft,title:titleOf(snapshot),score:snapshot.analysis ?? null,review:snapshot.review ?? null,
    stale:!!snapshot.stale,terms:snapshot.terms ?? [],budget:snapshot.budget ?? {word_count_mode:"flexible"}});
  navigate("studio");
  $(draft ? "draft" : "source").focus();
}
function render() {
  const search = $("search").value.trim().toLowerCase();
  const list = $("history");
  list.replaceChildren();
  for (const e of entries) {
    const kind = kindOf(e);
    if ($("kind").value && $("kind").value !== kind) continue;
    if (![titleOf(e),e.preview,e.mode].some(t => t?.toLowerCase().includes(search))) continue;
    const card = el("article",null,"card");
    const header = el("div",null,"row wrap");
    header.append(el("span",pretty(kind),"tag"),el("strong",titleOf(e)),el("span",null,"spacer"),
      el("small",e.timestamp ? new Date(e.timestamp).toLocaleString() : ""));
    const body = el("div",null,"row wrap");
    body.append(el("span",(e.words ?? "—") + " words · " + pct(e.human_after) + " human · " + pretty(e.status ?? e.verdict_after ?? e.mode)));
    body.append(el("span",null,"spacer"));
    if (e.output_path) body.append(button("Show file",() => api.reveal_in_explorer({path:e.output_path})));
    if (unsaved.has(e.id) || e.full_original != null || e.full_output != null) {
      body.append(button(unsaved.has(e.id) ? "Restore session copy" : "Restore",async () => {
        if ((state.doc.source || state.doc.draft) && !await ask("Restore this version?","The current editor contents will be replaced.")) return;
        restore(e);
      }));
    } else body.append(el("small","Metadata only"));
    body.append(button("Delete",() => mutate(() => api.delete_history_entry({id:e.id}))));
    card.append(header);
    if (e.preview) card.append(el("p",e.preview));
    if (e.files) {
      const detail = el("details");
      detail.append(el("summary",e.files.length + " documents"));
      for (const f of e.files) {
        const line = el("p",f.name + " · " + pretty(f.error ?? f.status ?? f.mesmer?.verdict));
        if (f.output) line.append(" ",button("Open",()=>api.open_path({path:f.output})));
        if (f.text) line.append(" ",button("Restore text",async () => {
          if (!await ask("Restore file text?","This replaces both editors with plain text.")) return;
          restore({title:f.name,full_original:f.original_text ?? f.text,full_output:f.text,analysis:f,review:f.pieces ? f : null});
        }));
        detail.append(line);
      }
      card.append(detail);
    }
    card.append(body);
    list.append(card);
  }
  if (!list.childElementCount) list.append(el("p","No matching versions. Rewrite, analyze or save a snapshot in Studio.","drop"));
}
async function health() {
  const h = await api.get_history_status();
  $("undo-history").disabled = !h.can_undo;
  $("health").textContent = h.persisted ? "Saved locally" : h.exists ? "On disk · no confirmed write" : "No saved history";
  $("backup").hidden = !h.backup;
  if (h.backup) {
    $("backup").textContent = "Recovered damaged history at " + h.backup;
    if ($("backup").dataset.shown !== h.backup) {
      toast($("backup").textContent,true);
      $("backup").dataset.shown = h.backup;
    }
  }
}
function mutate(operation) {
  writes = writes.then(async () => {
    try {
      entries = await operation() ?? [];
      render();
      await health();
      return true;
    } catch (err) {
      failure(err);
      try { await health(); } catch (error) { failure(error); }
      $("health").textContent = "History unavailable";
      return false;
    }
  });
  return writes;
}
export async function saveVersion(kind,doc,data,late = false,id = uuid()) {
  const after = data?.mesmer_after ?? data?.mesmer;
  const metadata = {id,timestamp:new Date().toISOString(),kind,mode:data?.detector_model_used ?? kind,
    words:data?.files ? data.files.reduce((n,f)=>n+(f.word_count ?? f.statistics?.words ?? 0),0) : wordCount(doc.draft || doc.source),
    human_before:human(data?.mesmer_before),human_after:human(after),verdict_after:after?.verdict ?? null,
    status:data?.status ?? (data?.files?.some(f=>f.error || f.status === "review_required") ? "review_required" : null)};
  const full = {...metadata,title:(late ? "Earlier revision · " : "") + doc.title,
    preview:(doc.draft || doc.source).slice(0,180),full_original:doc.source,full_output:doc.draft,
    analysis:doc.score,review:doc.review,stale:doc.stale,terms:doc.terms,budget:doc.budget};
  if (kind === "batch") {
    full.files = data.files;
    delete full.full_original;
    delete full.full_output;
  }
  const {retention,private:privateMode} = state.prefs;
  if (late && privateMode && kind !== "batch") unsaved.set(id,full);
  const entry = privateMode ? {...metadata,title:pretty(kind) + (late ? " · previous revision" : "")} : full;
  const ok = await mutate(() => api.save_history_entry({entry,retention}));
  if (!ok) {
    entries = [full,...entries.filter(e => e.id !== id)];
    render();
    return toast("Version is only available in this session.",true);
  }
  if (late) toast("Earlier revision saved separately in Library." + (privateMode ? " Text is available only this session." : ""));
  else if (kind === "snapshot") toast(privateMode ? "Metadata saved. Text is excluded." : "Snapshot saved.");
}
export function initLibrary() {
  $("private").checked = state.prefs.private;
  $("private").addEventListener("change",e=>prefer("private",e.target.checked));
  $("retention").value = state.prefs.retention;
  $("retention").addEventListener("change",({target}) => {
    if (target.reportValidity()) prefer("retention",target.valueAsNumber);
    else target.value = state.prefs.retention;
  });
  $("search").addEventListener("input",render);
  $("kind").addEventListener("change",render);
  $("clear-history").addEventListener("click",async () => {
    if (await ask("Clear library?","Undo is available until the next history change.")) await mutate(()=>api.clear_history());
  });
  $("undo-history").addEventListener("click",()=>mutate(()=>api.undo_history()));
  $("snapshot").addEventListener("click",()=>saveVersion("snapshot",state.doc,state.doc.score));
  return mutate(()=>api.load_history());
}
