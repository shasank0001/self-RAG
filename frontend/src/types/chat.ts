export type RetrievalMode = "grounded" | "parametric";

export type VerificationMode = "fast" | "balanced" | "strict";

export type RetrievalSourceType = "upload" | "text" | "web" | "notion" | "gdrive";

export type RetrievalFilters = {
  source_type?: RetrievalSourceType;
  source_name?: string;
  file_ext?: string;
  section_heading?: string;
};

export type BinRecord = {
  id: string;
  user_id: string;
  title: string;
  description?: string | null;
  vector_namespace: string;
  workspace_id?: string | null;
  visibility?: "private" | "workspace" | "restricted";
  contextual_retrieval_enabled?: boolean;
  can_edit?: boolean;
  can_manage?: boolean;
};

export type IngestionStatus = "queued" | "running" | "succeeded" | "failed";

export type IngestionAcceptedResponse = {
  job_id: string;
  item_id: string;
  bin_id: string;
  status: IngestionStatus;
  attempt_count: number;
  max_attempts: number;
};

export type IngestionStatusResponse = {
  job_id: string;
  item_id: string | null;
  bin_id: string;
  status: IngestionStatus;
  content_hash: string | null;
  attempt_count: number;
  max_attempts: number;
  last_error: string | null;
  queued_at: string;
  started_at: string | null;
  completed_at: string | null;
  updated_at: string;
};

export type Citation = {
  item_name: string;
  chunk_excerpt: string;
  bin_title: string;
  chunk_id: string;
  citation_index?: number | null;
  score?: number | null;
  bin_id?: string | null;
  item_id?: string | null;
  version?: number | null;
};

export type DocumentRecord = {
  id: string;
  name: string;
  uploaded_by: string;
  created_at: string;
  updated_at?: string;
  chunk_count: number;
  version?: number;
  change_note?: string | null;
  media_type?: string | null;
  source_type?: string;
  status: string;
  last_error: string | null;
};

export type DocumentPreviewChunk = {
  chunk_id: string;
  chunk_index: number;
  text: string;
};

export type DocumentVersionRecord = {
  id: string;
  version_number: number;
  source_name: string;
  uploaded_by: string | null;
  chunk_count: number;
  change_note: string | null;
  status: string;
  created_at: string;
};

export type DocumentPreviewResponse = {
  id: string;
  bin_id: string;
  name: string;
  source_type: string;
  media_type: string | null;
  version: number;
  change_note: string | null;
  uploaded_by: string;
  created_at: string;
  updated_at: string;
  chunk_count: number;
  status: string;
  last_error: string | null;
  highlighted_chunk_id: string | null;
  chunks: DocumentPreviewChunk[];
  versions: DocumentVersionRecord[];
};

export type ThinkingStatus = "started" | "completed" | "failed" | "skipped";

export type ThinkingStep = {
  step_id: string;
  node_name: string;
  label: string;
  status: ThinkingStatus;
  detail: string;
  attempt: number;
  provider?: string | null;
  model?: string | null;
  ts?: string;
};

export type SessionRecord = {
  id: string;
  user_id: string;
  title: string;
  initial_bin_ids: string[];
  last_active_bin_ids: string[];
  created_at?: string | null;
  updated_at?: string | null;
};

export type MessageRecord = {
  id: string;
  session_id: string;
  user_id: string;
  role: "user" | "assistant";
  content: string;
  bin_ids_used: string[];
  retrieval_mode: RetrievalMode | null;
  citations: Citation[] | Record<string, unknown>;
  provider_metadata: Record<string, unknown>;
  prompt_versions: Record<string, string>;
  access_changed?: boolean;
};

export type StreamDonePayload = {
  message_id: string;
  session_id: string;
  content: string;
  retrieval_mode: RetrievalMode;
  grounded?: boolean;
  abstained?: boolean;
  verification_mode?: VerificationMode;
  confidence?: number;
  citations: Citation[];
  bin_ids_used: string[];
  provider_metadata: Record<string, unknown>;
  prompt_versions: Record<string, string>;
};

export type StreamErrorPayload = {
  code: string;
  message: string;
  details?: Record<string, unknown>;
};

export type StreamThinkingPayload = ThinkingStep;

export type StreamEnvelope<T = Record<string, unknown>> = {
  id: string;
  event: string;
  data: T;
  ts: string;
};

export type StreamEventName =
  | "thinking"
  | "token"
  | "draft_reset"
  | "citations"
  | "tool_call"
  | "tool_result"
  | "agent_handoff"
  | "done"
  | "heartbeat"
  | "error";

export type ToolCallEventPayload = {
  id: string;
  name: string;
  arguments?: Record<string, unknown> | string;
  ts?: string;
};

export type ToolResultEventPayload = {
  id: string;
  name: string;
  status: "ok" | "error";
  summary: string;
  ts?: string;
};

export type AgentHandoffEventPayload = {
  id: string;
  agent_name: string;
  status: string;
  detail: string;
  ts?: string;
};

export type ExecutionEvent =
  | { kind: "thinking"; step: ThinkingStep }
  | ({ kind: "tool_call" } & ToolCallEventPayload)
  | ({ kind: "tool_result" } & ToolResultEventPayload)
  | ({ kind: "agent_handoff" } & AgentHandoffEventPayload);

export type SessionListItem = {
  id: string;
  title: string;
  lastMessageAt: string | null;
};
