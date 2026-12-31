import {$,all,navigate,toast} from "./dom.js";
import {icons} from "./icons.js";
import {failure} from "./ipc.js";
import {initJobs} from "./jobs.js";
import {initEditor} from "./editor.js";
import {initQueue} from "./queue.js";
import {initLibrary,saveVersion} from "./library.js";
import {initModels} from "./models.js";
import {initDiagnostics} from "./diagnostics.js";

window.addEventListener("error",event=>failure(event.error ?? event.message));
window.addEventListener("unhandledrejection",event=>{ event.preventDefault(); failure(event.reason); });

function shell() {
  icons();
  for (const b of all("nav button")) b.addEventListener("click",()=>navigate(b.dataset.page));
  for (const b of all("[data-close]")) b.addEventListener("click",()=>b.closest("dialog").close());
  $("settings").addEventListener("click",()=>{
    navigate("models"); $("preferences").scrollIntoView();
  });
  const win = window.__TAURI__?.window?.getCurrentWindow?.();
  if (win) {
    $("win-min").addEventListener("click",()=>win.minimize().catch(()=>{}));
    $("win-max").addEventListener("click",()=>win.toggleMaximize().catch(()=>{}));
    $("win-close").addEventListener("click",()=>win.close().catch(()=>{}));
  }
}
function recover(data,late,id) {
  if (data.files) return saveVersion("batch",{title:"Recovered batch",source:"",draft:""},data,false,id);
  if (typeof data.text === "string") {
    return saveVersion(data.pieces ? "rewrite" : "scan",{
      title:"Recovered job",source:data.original_text ?? data.text,draft:data.text,
      score:data,review:data.pieces ? data : null
    },data,true,id);
  }
  toast("Recovered job ended. Select the sentence again to regenerate alternatives.");
}
// Every subsystem has its own failure boundary, including native listeners.
for (const init of [shell,initLibrary,initEditor,initModels,initQueue,initDiagnostics,()=>initJobs(recover)]) {
  Promise.resolve().then(init).catch(err=>failure(err,init.name || "Startup"));
}
