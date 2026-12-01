export type WorkspaceRole = "owner" | "admin" | "editor" | "viewer";

export type Workspace = {
  id: string;
  name: string;
  role: WorkspaceRole;
};

export type Member = {
  id: string;
  user_id: string;
  email: string | null;
  role: WorkspaceRole;
  is_you: boolean;
};

export type Group = {
  id: string;
  name: string;
  kind: "department" | "project";
  user_ids: string[];
};

export type Invitation = {
  id: string;
  email: string;
  role: string;
  status: string;
  expires_at: string;
  token?: string;
};

export type Activity = {
  id: string;
  action: string;
  actor_id: string;
  created_at: string;
  details: Record<string, unknown>;
};
