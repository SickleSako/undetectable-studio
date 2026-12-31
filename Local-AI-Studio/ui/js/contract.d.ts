// Types from IPC_CONTRACT.md. Keep in sync with the native and worker contracts.
export type FileOutput = {output:string, bytes:number}
export type Extraction = {path:string,name:string,text:string}
export type HistoryEntry = {id:string, timestamp?:string, kind?:string, title?:string, mode?:string,
  words?:number, human_before?:number|null, human_after?:number|null, verdict_after?:string|null,
  output_path?:string|null, preview?:string, full_output?:string|null, full_original?:string|null,
  [key:string]:unknown}
export interface Commands {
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

export type Envelope = {job_id:string,seq:number,stage:string,timestamp:number,event:WorkerEvent}
export type WorkerEvent =
  | {type:"progress",stage:string,percent:number,detail:string,index?:number,file_index?:number,
      file_percent?:number,file_name?:string,detector_model?:DetectorId}
  | {type:"meta",llama_pid:number|null}
  | {type:"file_start",index:number,name:string,total_files:number}
  | {type:"file_done",index:number,result:FileRewrite|FileDetection|FileError}
  | {type:"result",data:WorkerResult}
  | {type:"error",message:string,traceback?:string}
  | {type:"cancelled"}

export type ModelId = "humanizer-12b"|"smaug-humanizer-12b"
export type DetectorId = "4b"|"9b"|"desklib"
export type Device = "cuda"|"cpu"
export type Model<T> = {id:T,display_name:string,file_path:string,installed:boolean,size_gb:number,
  prompt_style:"completion"|"chat"|"classifier",default_ctx:number,recommended_vram_gb:number,
  capabilities:string[]}
export type Registry = {humanizers:Model<ModelId>[],detectors:Model<DetectorId>[],default_model_id:ModelId|null}
export type GPU = {name:string,vram_used_mib:number,vram_total_mib:number,gpu_util_pct:number,temp_c:number}
export type SystemStatus = {gpu:GPU|null,llama_server_running:boolean,llama_server_managed:boolean,
  llama_server_url:string|null,humanizer_model_ready:boolean,llama_bin_ready:boolean,
  detector_model_ready:boolean,detector_9b_model_ready:boolean,python_ready:boolean,
  active_job_id:string|null,default_output_dir:string,
  paths:Record<"studio_dir"|"humanizer_dir"|"detector_dir"|"python_exe"|"worker_py"|"llama_server_exe"|
    "humanizer_model"|"detector_model"|"detector_9b_model"|"history_file"|"default_output_dir"|"bridge_config",string>}
export type Diagnostics = {owned_processes:{worker_pid:number|null,llama_pid:number|null},gpu:GPU|null,
  bridge:BridgeStatus|{online:false,error:string},recent_events:Pick<Envelope,"stage"|"timestamp"|"job_id"|"seq">[]}

export type DetectionOptions = {detector_model?:DetectorId,detector?:DetectorId,detectors?:DetectorId[],
  detector_device?:"auto"|Device}
export type Format = "preserve"|"strip_ai"|"mla"|"apa"|"clean"
export type Budget = {min_words?:number,max_words?:number,target_words?:number,
  word_count_mode?:"flexible"|"range"|"exact",count_scope?:"all"|"body_only"}
export type Options = Budget & DetectionOptions & {model_id?:ModelId,mode?:"humanize_verify"|"humanize_only",
  rewrite_scope?:"all"|"flagged_only",assignment_safe?:boolean,consensus_gate?:boolean,
  cross_model_escalation?:boolean,min_meaning_score?:number,max_parallel?:number,
  fast_filter_detector?:"auto"|"desklib"|"off",
  best_of?:number,seed?:number,score_before?:boolean,auto_reroll?:boolean,max_rerolls?:number,
  target_human_prob?:number,ctx_size?:number,locked_terms?:string[],strict_preservation?:boolean,
  preserve_quotes?:boolean,preserve_citations?:boolean,clean_punctuation?:boolean,
  verify_strict?:boolean,strict_9b?:boolean,acceptance_policy?:"primary_only"|"require_strict",
  reading_level?:"default"|"high_school"|"college"|"professional",candidates_preview?:boolean}
export type FileOptions = {paths:string[],output_dir?:string,output_path?:string,format_preset?:Format,
  clean_format?:boolean,strip_images?:boolean,strip_page_breaks?:boolean}
export type Item = {id?:string,text:string}
export type Slide = Item & {kind:"title"|"bullet"|"body"|"notes",max_words?:number,rewrite?:boolean}
export type Span = {start:number,end:number}
export type WorkerRequest =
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

export type Verdict = "human"|"ai"|"ai_edited"
export type P = number|null
export type Sentence = Span & {text:string,label:Verdict,p:[number,number,number]}
export type Window = Span & {ai_prob:number,owned_tokens:number}
export type Score = {status:"ok"|"insufficient_text"|"unavailable",verdict:Verdict|null,
  probs:{human:P,ai:P,ai_edited:P},words?:number,flagged_fraction:P,sentences:Sentence[],
  reason?:string|null,device?:Device,windows?:Window[],coverage?:{tokens:number,windows:number,
  subunits?:(Span & {sentence_index:number,token_start:number,token_end:number})[]}}
export type Scores = Partial<Record<DetectorId,Score>>
export type Stats = {words:number,sentences:number,avg_sentence_length:number,sentence_length_variance:number,
  burstiness:number,type_token_ratio:number,blocks:{paragraphs:number,headings:number,list_items:number}}
export type JudgeVerdict = "approve"|"warn"|"reject"
export type Judge = {meaning_score:number,ai_tell_count:number,ai_tells:string[],missing_entities:string[],
  entity_retention:number,polarity_ok:boolean,polarity_flips:string[],verdict:JudgeVerdict,reasons:string[]}
export type Preflight = {words_before:number,words_after:number,word_delta:number,budget_ok:boolean,
  preservation_ok:boolean,citations_ok:boolean,numbers_ok:boolean,quotes_ok:boolean,urls_ok:boolean,
  entities_ok:boolean,meaning_score:number,ai_tell_count:number,sections_total:number,
  sections_rewritten:number,sections_preserved_human:number,escalated_model_id:ModelId|null,
  detector_consensus:{enabled:boolean,passed:boolean,scores:Partial<Record<DetectorId,P>>},
  judge_verdict:JudgeVerdict}
export type Candidate = {meaning_score:number,ai_tell_count:number,judge_verdict:JudgeVerdict,judge_reasons:string[],
  text:string,human_prob:P,ai_prob:P,verdict:Verdict|null,word_delta:number,
  preservation_ok:boolean,issues:string[]}
export type Review = {status:"ok"|"review_required",issues:string[]}
export type Piece = {status:"ok"|"review_required"|"preserved_human",issues:string[],judge:Judge,
  preserved_human:boolean,id:number,line:number,kind:string,words_in:number,words_out:number,copy_rate:number,
  mesmer_human:P,fluency_penalty:number,tps:number,rerolled:boolean,preservation_ok:boolean}
  & Record<`${"added"|"missing"}_${"numbers"|"urls"|"quotes"|"citations"|"locked_terms"}`,string[]>
export type Rewrite = Review & {preflight:Preflight,escalated_model_id:ModelId|null,word_count:number,original_text:string,text:string,pieces:Piece[],model_id:ModelId|null,
  kept?:Record<string,number>,mesmer_before:Score|null,mesmer_after:Score|null,mesmer_after_strict_9b:Score|null,
  strict_9b_device_used:Device|null,strict_9b_skip_reason:string|null,detectors:Scores,statistics:Stats,
  detector_device_used:Device|null,detector_model_used:DetectorId|null,rerolled_chunks:number,
  rerolled_improved:number,reroll_rounds:number,avg_tps:number,seconds:number,
  candidates_preview?:{id:number,candidates:Candidate[]}[]}
export type Detection = {text:string,mesmer:Score,status:Score["status"],detectors:Scores,statistics:Stats,
  detector_model_used:DetectorId,device_used:Device|null,seconds:number}
export type SentenceResult = Review & {preflight:Preflight,escalated_model_id:ModelId|null,span:Span,original_text:string,candidates:Candidate[],detector_model_used:DetectorId}
export type Surgical = Rewrite & {targeted_paragraphs:number[],modified_paragraphs:number[],already_passing:boolean}
export type Presentation = Rewrite & {items:{id:string,kind:Slide["kind"],original_text:string,humanized_text:string,
  changed:boolean,skipped_reason:string|null,words_in:number,words_out:number,max_words:number|null,
  mesmer_human:P,missing_numbers:string[],added_numbers:string[],missing_urls:string[],
  missing_quotes:string[],missing_citations:string[]}[],rerolled_slots:number,
  mesmer_slides_before?:Score|null,mesmer_slides_after?:Score|null,mesmer_notes_before?:Score|null,mesmer_notes_after?:Score|null}
export type Inspection = {path:string,name:string,ext:string,size_bytes:number,words:number,chunks:number,headings:number,
  tables:number,images:number,kept:Record<string,number>,ai_markers:string[],preview:string}
export type FileError = {path:string,name:string,error:string,input?:string,status?:"error",seconds?:number}
export type Block = {index:number,kind:"paragraph"|"table_row",text:string}
export type XmlStats = {drawings:number,shading:number,borders:number,em_dashes:number}
export type FileRewrite = Rewrite & {input:string,name:string,output:string|null,output_name:string|null,
  prose_text?:string,blocks?:Block[],mesmer_prose_before?:Score|null,mesmer_prose_after?:Score|null,
  xml_before?:XmlStats,xml_after?:XmlStats,clean_format:boolean,format_preset:Format,strip_images:boolean,strip_page_breaks?:boolean}
export type FileDetection = Omit<Detection,"status"> & {path:string,name:string,prose_text:string,
  blocks:Block[]|null,mesmer_prose:Score|null}
export type BatchMeta = Pick<Rewrite,"seconds"|"avg_tps"|"detector_device_used"|"detector_model_used">
export type TextBatch = BatchMeta & {status:Review["status"],text_map:Record<string,string>,
  items:(Omit<Rewrite,"text"> & {id:string,humanized_text:string})[]}
export type FileBatch = BatchMeta & {files:(FileRewrite|FileError)[]}
export type ScanMeta = Pick<Detection,"device_used"|"detector_model_used"|"seconds">
export type ScanBatch = ScanMeta & {items:({id:string,text:string,mesmer:Score,statistics:Stats,detectors:Scores}|
  {id:string,text:string,mesmer:null,error:string})[]}
export type ScanFiles = ScanMeta & {files:(FileDetection|FileError)[]}
export type WorkerResult = Registry|{files:(Inspection|FileError)[]}|Extraction|FileOutput|Detection|ScanBatch|
  ScanFiles|Rewrite|TextBatch|FileBatch|SentenceResult|Surgical|Presentation

export type QueueItem = {id:string,action:string,label:string,source:string,transport:string,detector_model:string,
  candidates:number|null,queued_at:number}
export type BridgeStatus = {online:true,service:"local-ai-studio-bridge",version:string,instance_id:string,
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
export type Submission = Budget & Pick<Options,"model_id"|"detectors"|"locked_terms"|"max_rerolls"|"best_of"|
  "rewrite_scope"|"assignment_safe"|"consensus_gate"|"cross_model_escalation"|
  "strict_preservation"|"verify_strict"|"acceptance_policy"|"reading_level"|"target_human_prob"> &
  {operation:"rewrite"|"analyze"|"revise_sections"|"rewrite_docx"|"rewrite_batch",
   text?:string,items?:Item[],docx_base64?:string,target_paragraphs?:number[],strip_images?:boolean,
   strip_page_breaks?:boolean,format_preset?:Format,idempotency_key?:string,response_level?:"summary"|"diagnostic"|"full"}
export type JobState = "queued"|"running"|"cancelling"|"completed"|"review_required"|"cancelled"|"error"
export type Admission = {job_id:string,status:JobState,estimated_wait_s:number}
export type Summary = {preflight?:Preflight,escalated_model_id?:ModelId|null,id?:string,status?:string,issues?:string[],seconds?:number,word_count?:number,
  strict_9b_skip_reason?:string|null,strict_9b_device_used?:string|null,detector_model_used?:DetectorId,humanized_text?:string,text?:string,
  output_filename?:string,artifact_id?:string,items?:Summary[],verdict:Verdict|null,probs:Score["probs"]|null,
  statistics?:Stats|null,detectors?:Partial<Record<DetectorId,Pick<Score,"device"|"status"|"verdict"|"probs"|"reason">>>}
export type RemoteJob = {job_id:string,status:JobState,stage:string,percent:number,elapsed_s:number,error?:string,
  result?:{flagged_sentences_total:number} & (Summary|Rewrite|Detection|Surgical|Omit<TextBatch,"text_map">|
     (Omit<FileRewrite,"input"|"output"> & {artifact_id?:string,output_filename?:string}))}
export type Page = {entries:({id:string|null} & (
  {kind:"sentence",detector:DetectorId}&Sentence |
  {kind:"detector",detector:DetectorId,device:Device|null,status:string,verdict:Verdict|null,
   probs:Score["probs"],reason:string|null} |
  {kind:"preservation",piece:Piece} | {kind:"issues",issues:string[]}))[],total:number,next_cursor:number|null}
