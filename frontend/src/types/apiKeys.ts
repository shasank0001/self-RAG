export type ApiKeyRecord = {
  id: string;
  workspace_id: string | null;
  created_by: string;
  name: string;
  key_prefix: string;
  scopes: string[];
  allowed_bin_ids: string[] | null;
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  created_at: string | null;
};

export type ApiKeyCreatedRecord = ApiKeyRecord & {
  api_key: string;
};
