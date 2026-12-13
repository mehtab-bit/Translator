export interface Book {
  id: number;
  title_src: string;
  title_en: string | null;
  author_src: string | null;
  author_en: string | null;
  source_lang: "zh" | "ja";
  genre_preset: "zh_cultivation" | "zh_general" | "ja_ln" | "ja_general";
  honorifics_mode: "keep" | "localize" | "drop";
  status: "queued" | "running" | "paused" | "completed" | "error";
  total_chapters: number;
  total_paras: number;
  done_paras: number;
  progress_pct: number;
  qa_flagged_count: number;
  error_count: number;
  stale_count: number;
  glossary_count: number;
  glossary_rev: number;
  settings: {
    model_name?: string;
    profile?: string;
    polish_enabled?: boolean;
    critic_enabled?: boolean;
    consistency_enabled?: boolean;
    max_batch_src_tokens?: number;
    max_batch_paras?: number;
    style?: GlossaryStyle;
  };
}

export interface ModelProfile {
  name: string;
  label: string;
  source_lang: "zh" | "ja" | "any";
  model_file: string;
  ctx_ladder: number[];
  n_gpu_layers: number;
  temperature: number;
  retry_temperatures: number[];
  max_output_tokens: number | null;
  roles: string[];
}

export interface GpuStats {
  available: boolean;
  name?: string;
  vram_used_mb?: number;
  vram_total_mb?: number;
  temp_c?: number;
  util_pct?: number;
}

export interface SystemStatus {
  project_root: string;
  disk_free_gb: number;
  gpu: GpuStats;
  llama_binary_present: boolean;
  llama_running: boolean;
  llama_healthy: boolean;
  active_model: string | null;
  runtime_config: {
    ctx_size: number;
    cache_type_k: string;
    cache_type_v: string;
    external_base_url: string | null;
  };
  local_models: Array<{
    name: string;
    path: string;
    size_mb: number;
    active: boolean;
  }>;
  curated_models: Array<{
    id: string;
    label: string;
    repo_id: string;
    quant_hint: string;
    recommended_for: string;
    approx_gb: number;
  }>;
  download_state: {
    active: boolean;
    model_id: string;
    filename: string;
    downloaded_mb: number;
    total_mb: number;
    speed_mbps?: number;
    percent: number;
    status: string;
    error: string | null;
  };
  worker_busy: boolean;
  worker_pausing?: boolean;
  active_book_id: number | null;
  last_error?: string | null;
  schema_version: number;
}

export interface GlossaryTerm {
  id: number;
  book_id: number;
  src_term: string;
  reading: string | null;
  en_term: string;
  category: string;
  gender_pronoun: string | null;
  notes: string;
  locked: number;
  occurrences: number;
  rev: number;
  speech_style: string | null;
  relationships: string;
  name_variants: string;
}

export interface GlossaryStyle {
  honorific_policy: "keep" | "localize" | "drop" | string;
  term_treatment: "keep" | "translate" | "explain" | string;
  spelling: "US" | "UK" | string;
  name_order: "western" | "original" | string;
}

export interface GlossaryRevisionEntry {
  rev: number;
  action: "create" | "update" | "delete" | string;
  field: string;
  old_value: string | null;
  new_value: string | null;
  src_term: string;
  created_at: string;
}

export interface GlossaryRevisionHistory {
  book_id: number;
  glossary_rev: number;
  entries: GlossaryRevisionEntry[];
}

export interface RevisionAffected {
  paragraph_id: number;
  chapter_id: number;
  chapter_index: number;
  para_index: number;
  status: string;
  src: string;
  current: string;
  terms: string[];
  kind: "cosmetic" | "semantic" | string;
}

export interface RevisionPlan {
  book_id: number;
  glossary_rev: number;
  since_rev: number;
  changed_terms: {
    glossary_id: number | null;
    src_term: string;
    en_term: string | null;
    kind: string;
    changes: { field: string; old_value: string | null; new_value: string | null; kind: string }[];
  }[];
  affected: RevisionAffected[];
  affected_count: number;
  cosmetic_count: number;
  semantic_count: number;
  capped: boolean;
  limit: number;
  can_apply: boolean;
  renamed?: number;
  marked_stale?: number;
}

export interface ChapterItem {
  id: number;
  book_id: number;
  chapter_index: number;
  title_src: string | null;
  title_en: string | null;
  status: string;
  total_paras: number;
  done_paras: number;
  flagged_paras: number;
}

export interface ParagraphItem {
  id: number;
  para_index: number;
  src_text: string;
  trans_text: string | null;
  polish_text: string | null;
  manual_override: string | null;
  effective_en: string | null;
  status: string;
  qa_flags: string[];
}

export interface ExportChapterReadiness {
  chapter_id: number;
  chapter_index: number;
  title: string;
  total: number;
  done: number;
  flagged: number;
  error: number;
  pending: number;
  skipped: number;
  stale?: number;
  eligible: boolean;
}

export interface ExportReadiness {
  book_id: number;
  chapter_from: number;
  chapter_to: number;
  chapters: ExportChapterReadiness[];
  totals: {
    total: number;
    done: number;
    flagged: number;
    error: number;
    pending: number;
    skipped: number;
    stale?: number;
  };
  eligible: boolean;
}

export interface ExportSnapshot {
  id: number;
  book_id: number;
  snapshot_id: string;
  kind: "early" | "final";
  chapter_from: number;
  chapter_to: number;
  mode: string;
  file_sha256: string;
  file_size: number;
  pipeline_rev: string;
  glossary_rev: number;
  model_profile: string | null;
  created_at: string;
}

export interface PriorityRange {
  id: number;
  book_id: number;
  chapter_from: number;
  chapter_to: number;
  rank: number;
  status: "active" | "completed" | "cancelled";
  total_paras: number;
  done: number;
  pending: number;
  error: number;
  total: number;
  created_at: string;
  updated_at: string;
}

export interface CleanupOccurrence {
  paragraph_id: number;
  chapter_index: number;
  chapter_title: string | null;
  para_index: number;
}

export interface CleanupItem {
  text_hash: string;
  text: string;
  block_class: string;
  confidence: "high" | "medium" | "low" | null;
  state: string | null;
  reason: string | null;
  rule: string | null;
  status: string;
  occurrences: CleanupOccurrence[];
  context?: { before: string[]; after: string[] };
}

export interface CleanupSummary {
  book_id: number;
  total_paras: number;
  classes: Record<string, number>;
  suppressed: number;
  skipped: number;
  suppress_ratio: number;
  review_count: number;
  needs_attention: boolean;
}

export interface CleanupDecision {
  id: number;
  book_id: number;
  text_hash: string;
  block_class: string;
  decision: "suppress" | "keep";
  source: string;
  sample_text: string;
  created_at: string;
}

export interface CleanupPayload {
  summary: CleanupSummary;
  items: CleanupItem[];
  decisions: CleanupDecision[];
}

export async function apiFetch<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let msg = `Request failed (${res.status})`;
    let payload: unknown;
    try {
      const data = await res.json();
      payload = data.detail;
      if (typeof data.detail === "string") {
        msg = data.detail;
      } else if (data.detail && typeof data.detail === "object" && "message" in data.detail) {
        msg = String((data.detail as { message?: unknown }).message ?? msg);
      }
    } catch {
      // ignore
    }
    const error = new Error(msg) as Error & { payload?: unknown };
    error.payload = payload;
    throw error;
  }
  return res.json() as Promise<T>;
}
