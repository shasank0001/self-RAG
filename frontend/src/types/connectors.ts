export type ConnectorProvider = "web" | "notion" | "gdrive" | "github" | "local_folder";

export type OAuthProvidersStatus = {
  google: boolean;
  notion: boolean;
};

export type ConnectorSchedule = "manual" | "hourly" | "daily";

export type SyncRunStatus = "queued" | "running" | "succeeded" | "failed";

export type SyncTrigger = "manual" | "scheduled";

export type ConnectorRecord = {
  id: string;
  workspace_id: string | null;
  bin_id: string;
  bin_title: string | null;
  provider: ConnectorProvider;
  name: string;
  config: Record<string, unknown>;
  sync_schedule: ConnectorSchedule;
  enabled: boolean;
  has_credentials: boolean;
  key_hint: string | null;
  last_synced_at: string | null;
  last_sync_status: string | null;
  last_error: string | null;
  can_edit: boolean;
  created_at: string | null;
  updated_at: string | null;
};

export type SyncRunRecord = {
  id: string;
  connector_id: string;
  status: SyncRunStatus;
  trigger: SyncTrigger;
  items_added: number;
  items_updated: number;
  items_deleted: number;
  items_skipped: number;
  error_message: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string | null;
};
