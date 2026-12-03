export type MemoryKind = "semantic" | "episodic";

export type MemoryRecord = {
  id: string;
  user_id: string;
  workspace_id: string | null;
  kind: MemoryKind;
  content: string;
  source_session_id: string | null;
  enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
};

export type DigestCadence = "daily" | "weekly";

export type DigestScheduleRecord = {
  id: string;
  workspace_id: string | null;
  bin_id: string | null;
  bin_title: string | null;
  name: string;
  cadence: DigestCadence;
  enabled: boolean;
  last_run_at: string | null;
  last_run_status: string | null;
  can_manage?: boolean;
  created_at: string | null;
};

export type DigestCitation = {
  index?: number;
  item_id?: string | null;
  bin_id?: string | null;
  bin_title?: string | null;
  item_name?: string | null;
  version?: number | null;
  source_type?: string | null;
  updated_at?: string | null;
};

export type DigestRunRecord = {
  id: string;
  schedule_id: string;
  schedule_name: string | null;
  status: "queued" | "running" | "succeeded" | "failed";
  trigger: string;
  window_start: string | null;
  window_end: string | null;
  items_covered: number;
  summary_markdown: string;
  citations: DigestCitation[];
  error_message: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string | null;
};
