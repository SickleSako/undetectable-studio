# Local AI Studio IPC contract

Use window.__TAURI__.core.invoke(command, args) and window.__TAURI__.event.listen("studio-job-event", handler). Top-level Tauri argument names use camelCase. Nested Python requests and all returned fields use snake_case. Signatures below describe resolved Promise values. Commands reject with a message on failure, except get_bridge_status, which resolves an offline object. A nullable value is distinct from zero. File paths are absolute Windows strings.

## Tauri commands

```ts
type FileOutput = {output:string, bytes:number}
type Extraction = {path:string,name:string,text:string}
type HistoryEntry = {id:string, timestamp?:string, kind?:string, title?:string, mode?:string,
  words?:number, human_before?:number|null, human_after?:number|null, verdict_after?:string|null,
  output_path?:string|null, preview?:string, full_output?:string|null, full_original?:string|null,
  [key:string]:unknown}
interface Commands {
  get_system_status(args?:{skipGpu?:boolean}): SystemStatus
  get_model_registry(): Registry
  get_diagnostics_snapshot(): Diagnostics
  start_persistent_server(args?:{ctxSize?:number,modelId?:ModelId}): {
    running:true,url:string,model_id:ModelId,managed:boolean,already_running:boolean,pid?:number}
  stop_persistent_server(): {stopped:boolean}
  inspect_files(args:{paths:string[]}): {files:(Inspection|FileError)[]}
  extract_file_text(args:{path:string}): Extraction
  export_text_docx(args:{text:string,outputPath:string}): FileOutput
  export_text_file(args:{path:string,content:string}): FileOutput
  pick_documents(): string[]
  pick_output_folder(): string|null
  pick_save_path(args:{defaultName:string,kind:"docx"|"md"|"txt"}): string|null
  open_path(args:{path:string}): null
  reveal_in_explorer(args:{path:string}): null
  start_job(args:{payload:WorkerRequest}): {job_id:string}
  cancel_job(args?:{jobId?:string}): {cancelled:false}|{cancelled:true,status:"cancelling",job_id:string}
  get_active_job_snapshot(): {job_id:string|null,cancelling:boolean,last_seq:number,events:Envelope[]}
  load_history(): HistoryEntry[]
  save_history_entry(args:{entry:HistoryEntry,retention?:number}): HistoryEntry[]
  delete_history_entry(args:{id:string}): HistoryEntry[]
  clear_history(): null
  undo_history(): HistoryEntry[]
  get_history_status(): {persisted:boolean,backup:string|null,can_undo:boolean,exists:boolean}
  get_bridge_status(): BridgeStatus|{online:false,error:string}
  bridge_stop_models(): {stopped_warm_server:boolean,stopped_mesmer_worker:boolean,warm_server_online:boolean,
    mesmer_warm_model:string|null,stopped_gui:false,studio_gui_running:boolean}
  restart_mcp_bridge(): BridgeStatus & {restarted:true}
  bridge_job(args:{operation:"list"}): {jobs:{job_id:string,status:JobState}[]}
  bridge_job(args:{operation:"submit",payload:Submission}): Admission
  bridge_job(args:{operation:"get",jobId:string}): RemoteJob
  bridge_job(args:{operation:"cancel",jobId:string}): {job_id:string,status:JobState}
  bridge_job(args:{operation:"diagnostics",jobId:string,cursor?:number,limit?:number}): Page
}
```

A cancelled multi-file picker returns an empty array. Use the returned output path because saving can add a numeric suffix. open_path accepts directories and txt, md, markdown, docx, pptx, pdf, log and json files. History retains 60 entries by default, clamped to 1 through 500. A successful mutation supports one in-memory undo. persisted reports successful writes during this session. Corrupt history is moved to history.corrupt.TIMESTAMP.json and the operation rejects. Display the recovery path before continuing.

## Job events and replay

```ts
type Envelope = {job_id:string,seq:number,stage:string,timestamp:number,event:WorkerEvent}
type WorkerEvent =
  | {type:"progress",stage:string,percent:number,detail:string,index?:number,file_index?:number,
      file_percent?:number,file_name?:string,detector_model?:DetectorId}
  | {type:"meta",llama_pid:number|null}
  | {type:"file_start",index:number,name:string,total_files:number}
  | {type:"file_done",index:number,result:FileRewrite|FileDetection|FileError}
  | {type:"result",data:WorkerResult}
  | {type:"error",message:string,traceback?:string}
  | {type:"cancelled"}
```

Register the listener before invoking start_job. Read handler.payload, buffer by job_id and order by seq starting at 1. Fetch get_active_job_snapshot after admission and on reload. Merge and deduplicate on (job_id, seq). The last 128 events survive until the next admission, including the terminal event after job_id in the snapshot becomes null. The envelope always retains its original ID. Timestamp is Unix milliseconds. Stage falls back to the event type. Progress percentages run from 0 through 100 and can reset between files or rounds. Only result, error and cancelled are terminal. A cancellation request retains the slot until cleanup. Capture the editor revision on admission and preserve late results as separate versions if that revision changes.

## Model registry and machine state

```ts
type ModelId = "humanizer-12b"|"smaug-humanizer-12b"
type DetectorId = "4b"|"9b"|"desklib"
type Device = "cuda"|"cpu"
type Model<T> = {id:T,display_name:string,file_path:string,installed:boolean,size_gb:number,
  prompt_style:"completion"|"chat"|"classifier",default_ctx:number,recommended_vram_gb:number,
  capabilities:string[]}
type Registry = {humanizers:Model<ModelId>[],detectors:Model<DetectorId>[],default_model_id:ModelId|null}
type GPU = {name:string,vram_used_mib:number,vram_total_mib:number,gpu_util_pct:number,temp_c:number}
type SystemStatus = {gpu:GPU|null,llama_server_running:boolean,llama_server_managed:boolean,
  llama_server_url:string|null,humanizer_model_ready:boolean,llama_bin_ready:boolean,
  detector_model_ready:boolean,detector_9b_model_ready:boolean,python_ready:boolean,
  active_job_id:string|null,default_output_dir:string,
  paths:Record<"studio_dir"|"humanizer_dir"|"detector_dir"|"python_exe"|"worker_py"|"llama_server_exe"|
    "humanizer_model"|"detector_model"|"detector_9b_model"|"history_file"|"default_output_dir"|"bridge_config",string>}
type Diagnostics = {owned_processes:{worker_pid:number|null,llama_pid:number|null},gpu:GPU|null,
  bridge:BridgeStatus|{online:false,error:string},recent_events:Pick<Envelope,"stage"|"timestamp"|"job_id"|"seq">[]}
```

Model size uses GiB. Registry availability reflects weights found on disk. Default humanizer is the legacy model when present. A model mismatch on a running server rejects reuse. Explicitly stop a desktop-owned persistent server before switching model or granting the agent queue GPU access. The shared lock also covers warm residency. An unavailable GPU may produce a busy error. A separate desktop instance cannot cancel another instance's job.

## Python JSONL requests

The worker reads one UTF-8 JSON object on stdin and emits WorkerEvent lines. For Rust invocation, pass this object under payload. Omitted fields use defaults. Strings with enum types must match exactly.

```ts
type DetectionOptions = {detector_model?:DetectorId,detector?:DetectorId,detectors?:DetectorId[],
  detector_device?:"auto"|Device}
type Format = "preserve"|"strip_ai"|"mla"|"apa"|"clean"
type Budget = {min_words?:number,max_words?:number,target_words?:number,
  word_count_mode?:"flexible"|"range"|"exact",count_scope?:"all"|"body_only"}
type Options = Budget & DetectionOptions & {model_id?:ModelId,mode?:"humanize_verify"|"humanize_only",
  rewrite_scope?:"all"|"flagged_only",assignment_safe?:boolean,consensus_gate?:boolean,
  cross_model_escalation?:boolean,min_meaning_score?:number,max_parallel?:number,
  fast_filter_detector?:"auto"|"desklib"|"off",
  best_of?:number,seed?:number,score_before?:boolean,auto_reroll?:boolean,max_rerolls?:number,
  target_human_prob?:number,ctx_size?:number,locked_terms?:string[],strict_preservation?:boolean,
  preserve_quotes?:boolean,preserve_citations?:boolean,clean_punctuation?:boolean,
  verify_strict?:boolean,strict_9b?:boolean,acceptance_policy?:"primary_only"|"require_strict",
  reading_level?:"default"|"high_school"|"college"|"professional",candidates_preview?:boolean}
type FileOptions = {paths:string[],output_dir?:string,output_path?:string,format_preset?:Format,
  clean_format?:boolean,strip_images?:boolean,strip_page_breaks?:boolean}
type Item = {id?:string,text:string}
type Slide = Item & {kind:"title"|"bullet"|"body"|"notes",max_words?:number,rewrite?:boolean}
type Span = {start:number,end:number}
type WorkerRequest =
  | {action:"model_registry"}
  | {action:"inspect_files",paths:string[]}
  | {action:"extract_file_text",path:string}
  | {action:"export_text_docx",output_path:string,text:string}
  | (DetectionOptions & {action:"detect_text",text:string})
  | (DetectionOptions & {action:"detect_batch",items:Item[]})
  | (DetectionOptions & {action:"detect_files",paths:string[]})
  | (Options & {action:"humanize_text",text:string})
  | (Options & {action:"humanize_batch",items:Item[]})
  | (Options & FileOptions & {action:"humanize_files"|"batch"})
  | (Options & {action:"sentence_reroll",text:string,num_candidates?:number}
      & ({sentence_index:number}|{span:Span|[number,number]}))
  | (Options & {action:"surgical_reroll",text:string,target_paragraphs?:number[],candidates?:number})
  | (Options & {action:"humanize_presentation",items:Slide[],rewrite_titles?:boolean,
      min_bullet_words?:number,min_body_words?:number,min_title_words?:number,min_notes_words?:number})
```

Defaults are humanize_verify, best_of 2 (1–6), seed 42, ctx_size 4096, score_before and auto_reroll true, max_rerolls 2 (0–4), target_human_prob 0.82, primary_only, strict_preservation true, preserve_quotes and preserve_citations true, clean_punctuation true, verify_strict false and reading_level default. Word limits are nonnegative integers. Range needs either bound. Exact needs positive target_words. Flexible honors supplied bounds and uses target_words as guidance. Scope defaults to all. Budgets apply per text, batch item, file or targeted sentence. Document body_only uses prose and list blocks, with DOCX tables subject to the shared section classifier. Strict verification runs before file publication. require_strict suppresses publication on review. primary_only can return a review draft. Always show status and issues. A failed preservation check retains the source passage.

The primary detector is detector_model, then detector, then the first detectors entry, then 4b. Additional scores stay independent. Sentence indexes and paragraph indexes start at zero. Spans are half-open Unicode code-point positions in the exact analyzed string. Prefer sending a span from the returned sentence. In JS convert a Python position with Array.from(text).slice(0, position).join("").length before UTF-16 slicing. Sentence reroll returns only alternatives and the source span. Replace that exact range after checking the document revision. Default num_candidates is 4, clamped to 1–5. Standard previews contain up to 20 units with at most six candidates per unit.

### Rewrite controls

The four controls below work in worker requests, legacy bridge rewrites and queued submissions. OpenBot accepts them directly or through options. An explicit value overrides the corresponding options entry.

- `rewrite_scope` defaults to `all`. With verification, `flagged_only` scores the original document and sections together. Passing sections within budget stay unchanged. If only the document falls short, up to two weakest sections become eligible.
- `assignment_safe` defaults to false. It freezes course headers, dates, word counts and labeled prompts in text and DOCX jobs, protects statistical expressions, inline math, code and references, and rejects missing entities or changed negation. The default minimum lexical meaning score rises from 0.36 to 0.45. A worker can set `min_meaning_score` in [0,1]. Ordinary mode allows very short labels and slide fragments with little lexical evidence unless a threshold is explicit.
- `consensus_gate` defaults to false. Enabling it turns on verification and adds installed Desklib. Every available detector must meet the target. A low or insufficient score produces `consensus_below_target` and review status. Unavailable optional models are omitted from consensus scores.
- `cross_model_escalation` defaults to false. When at least two rerolls are allowed, sections still below target after round 1 can use the other installed 12B model from round 2. External and explicitly retained servers stay on their current model.

Context sizes through 8192 use two q8_0 slots, each with the requested context. Larger contexts use one slot. The worker caps concurrent draws at the slot count and `max_parallel` (default 2). Candidate order and seeds follow the original index. With rerolls, `fast_filter_detector` defaults to auto and uses installed Desklib for intermediate selection. Use off for primary-only selection. Final verification always uses the requested primary detector.

## Scores and worker results

```ts
type Verdict = "human"|"ai"|"ai_edited"
type P = number|null
type Sentence = Span & {text:string,label:Verdict,p:[number,number,number]}
type Window = Span & {ai_prob:number,owned_tokens:number}
type Score = {status:"ok"|"insufficient_text"|"unavailable",verdict:Verdict|null,
  probs:{human:P,ai:P,ai_edited:P},words?:number,flagged_fraction:P,sentences:Sentence[],
  reason?:string|null,device?:Device,windows?:Window[],coverage?:{tokens:number,windows:number,
  subunits?:(Span & {sentence_index:number,token_start:number,token_end:number})[]}}
type Scores = Partial<Record<DetectorId,Score>>
type Stats = {words:number,sentences:number,avg_sentence_length:number,sentence_length_variance:number,
  burstiness:number,type_token_ratio:number,blocks:{paragraphs:number,headings:number,list_items:number}}
type JudgeVerdict = "approve"|"warn"|"reject"
type Judge = {meaning_score:number,ai_tell_count:number,ai_tells:string[],missing_entities:string[],
  entity_retention:number,polarity_ok:boolean,polarity_flips:string[],verdict:JudgeVerdict,reasons:string[]}
type Preflight = {words_before:number,words_after:number,word_delta:number,budget_ok:boolean,
  preservation_ok:boolean,citations_ok:boolean,numbers_ok:boolean,quotes_ok:boolean,urls_ok:boolean,
  entities_ok:boolean,meaning_score:number,ai_tell_count:number,sections_total:number,
  sections_rewritten:number,sections_preserved_human:number,escalated_model_id:ModelId|null,
  detector_consensus:{enabled:boolean,passed:boolean,scores:Partial<Record<DetectorId,P>>},
  judge_verdict:JudgeVerdict}
type Candidate = {meaning_score:number,ai_tell_count:number,judge_verdict:JudgeVerdict,judge_reasons:string[],
  text:string,human_prob:P,ai_prob:P,verdict:Verdict|null,word_delta:number,
  preservation_ok:boolean,issues:string[]}
type Review = {status:"ok"|"review_required",issues:string[]}
type Piece = {status:"ok"|"review_required"|"preserved_human",issues:string[],judge:Judge,
  preserved_human:boolean,id:number,line:number,kind:string,words_in:number,words_out:number,copy_rate:number,
  mesmer_human:P,fluency_penalty:number,tps:number,rerolled:boolean,preservation_ok:boolean}
  & Record<`${"added"|"missing"}_${"numbers"|"urls"|"quotes"|"citations"|"locked_terms"}`,string[]>
type Rewrite = Review & {preflight:Preflight,escalated_model_id:ModelId|null,word_count:number,original_text:string,text:string,pieces:Piece[],model_id:ModelId|null,
  kept?:Record<string,number>,mesmer_before:Score|null,mesmer_after:Score|null,mesmer_after_strict_9b:Score|null,
  strict_9b_device_used:Device|null,strict_9b_skip_reason:string|null,detectors:Scores,statistics:Stats,
  detector_device_used:Device|null,detector_model_used:DetectorId|null,rerolled_chunks:number,
  rerolled_improved:number,reroll_rounds:number,avg_tps:number,seconds:number,
  candidates_preview?:{id:number,candidates:Candidate[]}[]}
type Detection = {text:string,mesmer:Score,status:Score["status"],detectors:Scores,statistics:Stats,
  detector_model_used:DetectorId,device_used:Device|null,seconds:number}
type SentenceResult = Review & {preflight:Preflight,escalated_model_id:ModelId|null,span:Span,original_text:string,candidates:Candidate[],detector_model_used:DetectorId}
type Surgical = Rewrite & {targeted_paragraphs:number[],modified_paragraphs:number[],already_passing:boolean}
type Presentation = Rewrite & {items:{id:string,kind:Slide["kind"],original_text:string,humanized_text:string,
  changed:boolean,skipped_reason:string|null,words_in:number,words_out:number,max_words:number|null,
  mesmer_human:P,missing_numbers:string[],added_numbers:string[],missing_urls:string[],
  missing_quotes:string[],missing_citations:string[]}[],rerolled_slots:number,
  mesmer_slides_before?:Score|null,mesmer_slides_after?:Score|null,mesmer_notes_before?:Score|null,mesmer_notes_after?:Score|null}
type Inspection = {path:string,name:string,ext:string,size_bytes:number,words:number,chunks:number,headings:number,
  tables:number,images:number,kept:Record<string,number>,ai_markers:string[],preview:string}
type FileError = {path:string,name:string,error:string,input?:string,status?:"error",seconds?:number}
type Block = {index:number,kind:"paragraph"|"table_row",text:string}
type XmlStats = {drawings:number,shading:number,borders:number,em_dashes:number}
type FileRewrite = Rewrite & {input:string,name:string,output:string|null,output_name:string|null,
  prose_text?:string,blocks?:Block[],mesmer_prose_before?:Score|null,mesmer_prose_after?:Score|null,
  xml_before?:XmlStats,xml_after?:XmlStats,clean_format:boolean,format_preset:Format,strip_images:boolean,strip_page_breaks?:boolean}
type FileDetection = Omit<Detection,"status"> & {path:string,name:string,prose_text:string,
  blocks:Block[]|null,mesmer_prose:Score|null}
type BatchMeta = Pick<Rewrite,"seconds"|"avg_tps"|"detector_device_used"|"detector_model_used">
type TextBatch = BatchMeta & {status:Review["status"],text_map:Record<string,string>,
  items:(Omit<Rewrite,"text"> & {id:string,humanized_text:string})[]}
type FileBatch = BatchMeta & {files:(FileRewrite|FileError)[]}
type ScanMeta = Pick<Detection,"device_used"|"detector_model_used"|"seconds">
type ScanBatch = ScanMeta & {items:({id:string,text:string,mesmer:Score,statistics:Stats,detectors:Scores}|
  {id:string,text:string,mesmer:null,error:string})[]}
type ScanFiles = ScanMeta & {files:(FileDetection|FileError)[]}
type WorkerResult = Registry|{files:(Inspection|FileError)[]}|Extraction|FileOutput|Detection|ScanBatch|
  ScanFiles|Rewrite|TextBatch|FileBatch|SentenceResult|Surgical|Presentation
```

| Action | Result |
|---|---|
| model_registry | Registry |
| inspect_files | {files:(Inspection or FileError)[]} |
| extract_file_text | Extraction |
| export_text_docx | FileOutput |
| detect_text, detect_batch, detect_files | Detection, ScanBatch, ScanFiles respectively |
| humanize_text, humanize_batch | Rewrite, TextBatch respectively |
| humanize_files, batch | FileBatch |
| sentence_reroll, surgical_reroll, humanize_presentation | SentenceResult, Surgical, Presentation respectively |

Each preflight describes the returned text after any rollback, including the requested counting scope. Section counts exclude structural blocks. Pieces report retained text and issues, while candidate previews expose rejected attempts. Compact and queued summary results retain the scorecard per document or batch item.

Mesmer sentence p order is human, ai, ai_edited. Subunit offsets identify the owning source sentence and token range within it. Desklib supplies binary probabilities and windows. Its ai_edited is null. Missing scores render as unavailable. Statistical burstiness is population standard deviation divided by mean sentence length. Inspect per-file errors even after an outer result event.

## Agent queue

Use bridge_job for authenticated WebView access. Keep bearer credentials in Rust. Desktop UUIDs and bridge job IDs have separate cancellation commands. Bridge list and get operate on async submissions. BridgeStatus also reports legacy synchronous work.

```ts
type QueueItem = {id:string,action:string,label:string,source:string,transport:string,detector_model:string,
  candidates:number|null,queued_at:number}
type BridgeStatus = {online:true,service:"local-ai-studio-bridge",version:string,instance_id:string,
  busy:boolean,queue_depth:number,queue_waiting:number,active_action:string|null,active_elapsed_s:P,
  active_job:(QueueItem & {started_at:number,wait_s:number,elapsed_s:number,stage:string,percent:number,
    detail:string,tok_per_s:P})|null,
  queued_jobs:(QueueItem & {position:number,waiting_s:number})[],
  recent_jobs:(QueueItem & {status:string,summary:string,error:string|null,started_at:P,finished_at:number,
    wait_s:number,duration_s:number})[],tailscale_ip:string|null,vm_tunnel_connected:boolean,
  gpu:(GPU & {vram_free_mib:number})|null,gpu_reserved:boolean,resident_gpu_model:string,
  warm_server_online:boolean|null,warm_server_managed:boolean,warm_server_pid:P,
  mesmer_warm_model:DetectorId|null,mesmer_warm_device:Device|null,idle_unload_seconds:number,
  idle_seconds_remaining:P,studio_gui_running:boolean|null,
  models:{humanizer_12b_q6k:boolean,mesmer_4b:boolean,mesmer_9b:boolean},
  owned_processes:{llama_pid:P,llama_created:P,mesmer_pid:P,mesmer_created:P}}
type Submission = Budget & Pick<Options,"model_id"|"detectors"|"locked_terms"|"max_rerolls"|"best_of"|
  "rewrite_scope"|"assignment_safe"|"consensus_gate"|"cross_model_escalation"|
  "strict_preservation"|"verify_strict"|"acceptance_policy"|"reading_level"|"target_human_prob"> &
  {operation:"rewrite"|"analyze"|"revise_sections"|"rewrite_docx"|"rewrite_batch",
   text?:string,items?:Item[],docx_base64?:string,target_paragraphs?:number[],strip_images?:boolean,
   strip_page_breaks?:boolean,format_preset?:Format,idempotency_key?:string,response_level?:"summary"|"diagnostic"|"full"}
type JobState = "queued"|"running"|"cancelling"|"completed"|"review_required"|"cancelled"|"error"
type Admission = {job_id:string,status:JobState,estimated_wait_s:number}
type Summary = {preflight?:Preflight,escalated_model_id?:ModelId|null,id?:string,status?:string,issues?:string[],seconds?:number,word_count?:number,
  strict_9b_skip_reason?:string|null,strict_9b_device_used?:string|null,detector_model_used?:DetectorId,humanized_text?:string,text?:string,
  output_filename?:string,artifact_id?:string,items?:Summary[],verdict:Verdict|null,probs:Score["probs"]|null,
  statistics?:Stats|null,detectors?:Partial<Record<DetectorId,Pick<Score,"device"|"status"|"verdict"|"probs"|"reason">>>}
type RemoteJob = {job_id:string,status:JobState,stage:string,percent:number,elapsed_s:number,error?:string,
  result?:{flagged_sentences_total:number} & (Summary|Rewrite|Detection|Surgical|Omit<TextBatch,"text_map">|
     (Omit<FileRewrite,"input"|"output"> & {artifact_id?:string,output_filename?:string}))}
type Page = {entries:({id:string|null} & (
  {kind:"sentence",detector:DetectorId}&Sentence |
  {kind:"detector",detector:DetectorId,device:Device|null,status:string,verdict:Verdict|null,
   probs:Score["probs"],reason:string|null} |
  {kind:"preservation",piece:Piece} | {kind:"issues",issues:string[]}))[],total:number,next_cursor:number|null}
```

Bridge timestamps are Unix seconds. Process creation values are Windows FILETIME identifiers. Use POST /api/jobs to submit and GET /api/jobs or /api/jobs/{job_id} for status. Reusing the same idempotency key and payload returns the existing ID. A conflicting payload fails. Results and keys live in memory for up to 64 jobs and expire on eviction or restart. Use GET /api/jobs/{job_id}/diagnostics?cursor=0&limit=20 for pages of 1–100 entries. POST /api/jobs/{job_id}/cancel requests cancellation. GET /api/jobs/{job_id}/artifact returns DOCX bytes for a successful file publication. The binary endpoint requires the authenticated REST client. GET /api/models returns Registry. GET /api/studio/status returns {ready,busy,queue_depth,loaded_models,installed_models}. GET /api/status returns the BridgeStatus fields except online, which Rust supplies.

MCP exposes studio_status, submit_job, get_job, get_diagnostics and cancel_job. studio_status accepts compact=false for expanded telemetry. Use summary for normal polling, diagnostic for detector breakdown, and full for detailed worker fields. For rewrite_docx send docx_base64, for rewrite_batch send items, and for other operations send text. The HTTP request limit is 25 MiB including base64 overhead.
