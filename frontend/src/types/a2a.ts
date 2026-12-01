export type A2ASkill = {
  id?: string;
  name?: string;
  description?: string;
};

export type A2APeerRecord = {
  id: string;
  workspace_id: string | null;
  name: string;
  agent_card_url: string;
  endpoint_url: string | null;
  has_auth_header: boolean;
  key_hint: string | null;
  enabled: boolean;
  require_approval: boolean;
  capabilities: Record<string, unknown>;
  skills: A2ASkill[];
  can_manage?: boolean;
  last_discovered_at: string | null;
  created_at: string | null;
  updated_at: string | null;
};

export type A2ADelegateResponse = {
  peer_id: string;
  peer_name: string;
  task_id: string;
  state: string;
  text: string;
  data: Record<string, unknown>[];
};
