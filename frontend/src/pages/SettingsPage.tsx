import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { lazy, Suspense, useEffect, useState, type FormEvent } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace, type Workspace } from "@/lib/workspace/context";
import type { Activity, Group, Invitation, Member } from "@/types/workspace";

const A2APeersPanel = lazy(() =>
  import("@/components/A2APeersPanel").then((m) => ({ default: m.A2APeersPanel })),
);
const ApiKeysMcpPanel = lazy(() =>
  import("@/components/ApiKeysMcpPanel").then((m) => ({ default: m.ApiKeysMcpPanel })),
);
const ConnectorSourcesPanel = lazy(() =>
  import("@/components/ConnectorSourcesPanel").then((m) => ({ default: m.ConnectorSourcesPanel })),
);
const DigestsPanel = lazy(() =>
  import("@/components/DigestsPanel").then((m) => ({ default: m.DigestsPanel })),
);
const MemoriesPanel = lazy(() =>
  import("@/components/MemoriesPanel").then((m) => ({ default: m.MemoriesPanel })),
);
const ModelsRagSettingsPanel = lazy(() =>
  import("@/components/ModelsRagSettingsPanel").then((m) => ({
    default: m.ModelsRagSettingsPanel,
  })),
);

export type { Group, Member };

const SETTINGS_TAB_SLUGS: Record<string, string> = {
  workspace: "Workspace",
  "models-rag": "Models & RAG",
  sources: "Sources",
  "api-mcp": "API & MCP",
  a2a: "Agents (A2A)",
  memories: "Memories",
  digests: "Digests",
  people: "People",
  groups: "Departments & projects",
  activity: "Activity",
};

const LABEL_TO_TAB_SLUG: Record<string, string> = Object.fromEntries(
  Object.entries(SETTINGS_TAB_SLUGS).map(([slug, label]) => [label, slug]),
);

function readInitialSettingsTab(): string {
  if (typeof window === "undefined") return "Workspace";
  const slug = new URLSearchParams(window.location.search).get("tab")?.toLowerCase();
  return (slug && SETTINGS_TAB_SLUGS[slug]) || "Workspace";
}

function syncSettingsTabUrl(label: string): void {
  if (typeof window === "undefined") return;
  try {
    const slug = LABEL_TO_TAB_SLUG[label];
    if (!slug) return;
    const url = new URL(window.location.href);
    url.searchParams.set("tab", slug);
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  } catch {
    // Ignore history restrictions in non-browser test runners.
  }
}

export function SettingsPage() {
  const { workspace, selectWorkspace } = useWorkspace();
  const client = useQueryClient();
  const [tab, setTab] = useState(readInitialSettingsTab);
  const [name, setName] = useState(workspace?.name ?? "");

  useEffect(() => {
    setName(workspace?.name ?? "");
  }, [workspace?.id, workspace?.name]);

  useEffect(() => {
    const onPopState = () => {
      setTab(readInitialSettingsTab());
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);
  const [email, setEmail] = useState("");
  const [role, setRole] = useState("editor");
  const [inviteLink, setInviteLink] = useState("");
  const [notice, setNotice] = useState("");
  const [groupId, setGroupId] = useState<string | null>(null);
  const [groupName, setGroupName] = useState("");
  const [groupKind, setGroupKind] = useState<"department" | "project">(
    "department",
  );
  const [groupUsers, setGroupUsers] = useState<string[]>([]);
  const [originalGroupUsers, setOriginalGroupUsers] = useState<string[]>([]);
  const [memberOffset, setMemberOffset] = useState(0);
  const [activityOffset, setActivityOffset] = useState(0);
  const [activityActorFilter, setActivityActorFilter] = useState<
    "all" | "agent" | "user"
  >("all");
  const [confirmAction, setConfirmAction] = useState<{
    title: string;
    description: string;
    confirmLabel: string;
    path: string;
  } | null>(null);
  const admin = workspace?.role === "owner" || workspace?.role === "admin";
  const base = `/api/v1/workspaces/${workspace?.id}`;
  const needsOrgPeople = tab === "People" || tab === "Departments & projects";
  const members = useQuery({
    queryKey: ["members", memberOffset],
    enabled: !!workspace && needsOrgPeople,
    queryFn: () =>
      apiFetch<Member[]>(`${base}/members?offset=${memberOffset}&limit=100`),
  });
  const groups = useQuery({
    queryKey: ["groups"],
    enabled: !!workspace && tab === "Departments & projects",
    queryFn: () => apiFetch<Group[]>(`${base}/groups`),
  });
  const invitations = useQuery({
    queryKey: ["invitations"],
    enabled: !!admin && tab === "People",
    queryFn: () => apiFetch<Invitation[]>(`${base}/invitations`),
  });
  const activity = useQuery({
    queryKey: ["activity", activityOffset, activityActorFilter],
    enabled: !!admin && tab === "Activity",
    queryFn: () => {
      const params = new URLSearchParams({ offset: String(activityOffset) });
      if (activityActorFilter !== "all") {
        params.set("actor_type", activityActorFilter);
      }
      return apiFetch<Activity[]>(`${base}/activity?${params.toString()}`);
    },
  });
  const mutation = useMutation({
    mutationFn: ({
      path,
      method,
      body,
    }: {
      path: string;
      method: string;
      body?: unknown;
    }) => apiFetch<unknown>(path, { method, body }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ["workspaces"] });
      void client.invalidateQueries({ queryKey: ["members"] });
      void client.invalidateQueries({ queryKey: ["groups"] });
      void client.invalidateQueries({ queryKey: ["invitations"] });
      void client.invalidateQueries({ queryKey: ["activity"] });
    },
  });
  const run = async (path: string, method: string, body?: unknown) => {
    setNotice("");
    try {
      return await mutation.mutateAsync({ path, method, body });
    } catch {
      return undefined;
    }
  };
  const onCompany = async (event: FormEvent) => {
    event.preventDefault();
    const result = await run(
      workspace ? base : "/api/v1/workspaces",
      workspace ? "PATCH" : "POST",
      { name },
    );
    if (result) {
      selectWorkspace(result as Workspace);
      setNotice("Workspace saved.");
    }
  };
  return (
    <section className="page-card company-page">
      <header className="bins-header">
        <div>
          <span className="bin-step-kicker">
            {workspace ? workspace.name : "Personal workspace"}
          </span>
          <h2>Settings</h2>
          <p className="bins-subtitle">
            {workspace
              ? `Your role: ${workspace.role}. Conversations stay private to their author.`
              : "Bring your company’s knowledge together in a shared workspace."}
          </p>
        </div>
      </header>
      <div className="settings-shell">
        <aside className="settings-rail" aria-label="Settings sections">
          {(
            [
              {
                heading: "Workspace",
                items: workspace
                  ? [
                      "Workspace",
                      "People",
                      "Departments & projects",
                      ...(admin ? ["Activity"] : []),
                    ]
                  : ["Workspace"],
              },
              {
                heading: "Knowledge & AI",
                items: ["Models & RAG", "Sources", "Memories", "Digests"],
              },
              {
                heading: "Developer & Integrations",
                items: ["API & MCP", "Agents (A2A)"],
              },
            ] as const
          ).map((group) => (
            <div key={group.heading} className="settings-rail-group">
              <p className="settings-rail-heading">{group.heading}</p>
              <div className="company-tabs settings-rail-items">
                {group.items.map((label) => (
                  <button
                    key={label}
                    type="button"
                    className={tab === label ? "active" : ""}
                    aria-pressed={tab === label}
                    onClick={() => {
                      setTab(label);
                      syncSettingsTabUrl(label);
                      mutation.reset();
                      setNotice("");
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>
          ))}
        </aside>
        <div className="settings-main">
          {mutation.error ? (
            <p className="bins-inline-error" role="alert">
              {mutation.error.message}
            </p>
          ) : null}
          {notice ? (
            <p role="status" className="company-notice">
              {notice}
            </p>
          ) : null}
          <Suspense
            fallback={
              <div className="route-loading-skeleton" aria-busy="true">
                <div className="skeleton-bar skeleton-title" />
                <div className="skeleton-bar skeleton-line" />
              </div>
            }
          >
            {tab === "Models & RAG" ? <ModelsRagSettingsPanel /> : null}
            {tab === "Sources" ? <ConnectorSourcesPanel /> : null}
            {tab === "API & MCP" ? <ApiKeysMcpPanel /> : null}
            {tab === "Agents (A2A)" ? <A2APeersPanel /> : null}
            {tab === "Memories" ? <MemoriesPanel /> : null}
            {tab === "Digests" ? <DigestsPanel /> : null}
          </Suspense>
      {tab === "Workspace" ? (
        <div className="company-two-column">
          <article className="bin-workbench-card">
            <h3>{workspace ? "Company details" : "Create a company"}</h3>
            <p className="bin-panel-copy">
              {workspace
                ? "A clear name helps people choose the right workspace."
                : "You’ll become the owner. Your personal bins stay private; add company documents in the new workspace."}
            </p>
            {!workspace || admin ? (
              <form
                className="bin-form"
                onSubmit={(event) => void onCompany(event)}
              >
                <label>
                  Company name
                  <input
                    value={name}
                    onChange={(event) => setName(event.target.value)}
                    required
                    maxLength={120}
                    placeholder="Example: Acme"
                  />
                </label>
                <button
                  className="bins-primary-button"
                  disabled={!name.trim() || mutation.isPending}
                >
                  {mutation.isPending
                    ? "Saving…"
                    : workspace
                      ? "Save name"
                      : "Create workspace"}
                </button>
              </form>
            ) : (
              <p>{workspace.name}</p>
            )}
          </article>
          <article className="bin-workbench-card">
            <h3>A place for every collection</h3>
            <p>
              <strong>Private</strong> — only the bin owner can read it.
            </p>
            <p>
              <strong>Company</strong> — every member can read; editors can
              contribute.
            </p>
            <p>
              <strong>Restricted</strong> — share with selected people,
              departments, or projects.
            </p>
            <p className="bin-panel-copy">
              Administrators manage company and restricted bins. Workspace
              viewers always have read-only access.
            </p>
          </article>
        </div>
      ) : null}
      {workspace && tab === "People" ? (
        <>
          {admin ? (
            <article className="bin-workbench-card">
              <h3>Invite a colleague</h3>
              <p className="bin-panel-copy">
                Create a link and share it with the invited person. It expires
                in seven days and requires their verified email. No email is
                sent automatically.
              </p>
              <form
                className="company-inline-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  void (async () => {
                    const result = (await run(`${base}/invitations`, "POST", {
                      email,
                      role,
                    })) as Invitation | undefined;
                    if (result?.token) {
                      setInviteLink(
                        `${window.location.origin}/invite#token=${encodeURIComponent(result.token)}`,
                      );
                      setEmail("");
                    }
                  })();
                }}
              >
                <label>
                  Email
                  <input
                    type="email"
                    required
                    maxLength={320}
                    value={email}
                    onChange={(event) => setEmail(event.target.value)}
                    placeholder="colleague@company.com"
                  />
                </label>
                <label>
                  Role
                  <select
                    value={role}
                    onChange={(event) => setRole(event.target.value)}
                  >
                    <option value="editor">Editor</option>
                    <option value="viewer">Viewer</option>
                    <option value="admin">Admin</option>
                  </select>
                </label>
                <button
                  className="bins-primary-button"
                  disabled={mutation.isPending}
                >
                  Create invite link
                </button>
              </form>
              {inviteLink ? (
                <div className="invite-link">
                  <label>
                    Copy this link now
                    <input
                      readOnly
                      value={inviteLink}
                      onFocus={(event) => event.target.select()}
                    />
                  </label>
                  <button
                    onClick={() =>
                      void navigator.clipboard
                        .writeText(inviteLink)
                        .then(() => setNotice("Invitation link copied."))
                        .catch(() =>
                          setNotice("Select and copy the link above."),
                        )
                    }
                  >
                    Copy link
                  </button>
                </div>
              ) : null}
            </article>
          ) : null}
          <h3>Members</h3>
          <p className="bin-panel-copy">
            Owners can transfer ownership by promoting another member. Keep at
            least one owner.
          </p>
          {members.isLoading ? <p>Loading members…</p> : null}
          {members.error ? (
            <p role="alert" className="bins-inline-error">
              {members.error.message}
            </p>
          ) : null}
          <div className="company-table-wrap">
            <table className="company-table">
              <thead>
                <tr>
                  <th>Person</th>
                  <th>Role</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {members.data?.map((member) => (
                  <tr key={member.id}>
                    <td>
                      {member.email ?? `Member ${member.user_id.slice(0, 8)}`}
                      {member.is_you ? " (you)" : ""}
                    </td>
                    <td>{member.role}</td>
                    <td>
                      {admin &&
                      (workspace.role === "owner" ||
                        member.role !== "owner") ? (
                        <div className="company-row-actions">
                          <label
                            className="sr-only"
                            htmlFor={`role-${member.id}`}
                          >
                            Role for {member.email ?? "member"}
                          </label>
                          <select
                            id={`role-${member.id}`}
                            value={member.role}
                            disabled={mutation.isPending}
                            onChange={(event) =>
                              void run(
                                `${base}/members/${member.id}`,
                                "PATCH",
                                { role: event.target.value },
                              )
                            }
                          >
                            {workspace.role === "owner" ? (
                              <option value="owner">Owner</option>
                            ) : null}
                            <option value="admin">Admin</option>
                            <option value="editor">Editor</option>
                            <option value="viewer">Viewer</option>
                          </select>
                          <button
                            className="company-danger"
                            disabled={mutation.isPending}
                            onClick={() =>
                              setConfirmAction({
                                title: `Remove ${member.email ?? "this member"}?`,
                                description: `Their access to ${workspace.name} and its shared bins will end immediately.`,
                                confirmLabel: "Remove member",
                                path: `${base}/members/${member.id}`,
                              })
                            }
                          >
                            Remove
                          </button>
                        </div>
                      ) : (
                        "—"
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="company-row-actions">
            <button
              disabled={!memberOffset}
              onClick={() =>
                setMemberOffset((value) => Math.max(0, value - 100))
              }
            >
              Previous
            </button>
            <button
              disabled={(members.data?.length ?? 0) < 100}
              onClick={() => setMemberOffset((value) => value + 100)}
            >
              Next members
            </button>
          </div>
          {admin ? (
            <>
              <h3>Invitations</h3>
              {invitations.error ? (
                <p role="alert">{invitations.error.message}</p>
              ) : null}
              <div className="company-list">
                {invitations.data?.map((invite) => (
                  <article key={invite.id}>
                    <div>
                      <strong>{invite.email}</strong>
                      <p>
                        {invite.role} · {invite.status} · expires{" "}
                        {new Date(invite.expires_at).toLocaleDateString()}
                      </p>
                    </div>
                    {invite.status === "pending" ? (
                      <button
                        disabled={mutation.isPending}
                        onClick={() =>
                          void run(
                            `${base}/invitations/${invite.id}`,
                            "DELETE",
                          ).then(() => setInviteLink(""))
                        }
                      >
                        Revoke
                      </button>
                    ) : null}
                  </article>
                ))}
                {invitations.data?.length === 0 ? (
                  <p>No invitations yet.</p>
                ) : null}
              </div>
            </>
          ) : null}
        </>
      ) : null}
      {workspace && tab === "Departments & projects" ? (
        <div className="company-two-column">
          <article className="bin-workbench-card">
            <h3>Departments & projects</h3>
            <p className="bin-panel-copy">
              Create groups once, then grant the group access from a bin’s
              Access panel.
            </p>
            {groups.error ? <p role="alert">{groups.error.message}</p> : null}
            <div className="company-list">
              {groups.data?.map((group) => (
                <article key={group.id}>
                  <div>
                    <strong>{group.name}</strong>
                    <p>
                      {group.kind} · {group.user_ids.length} members
                    </p>
                  </div>
                  {admin ? (
                    <div className="company-row-actions">
                      <button
                        onClick={() => {
                          setGroupId(group.id);
                          setGroupName(group.name);
                          setGroupKind(group.kind);
                          setGroupUsers(group.user_ids);
                          setOriginalGroupUsers(group.user_ids);
                        }}
                      >
                        Edit
                      </button>
                      <button
                        className="company-danger"
                        disabled={mutation.isPending}
                        onClick={() =>
                          setConfirmAction({
                            title: `Delete ${group.name}?`,
                            description:
                              "All bin access grants assigned to this group will be removed.",
                            confirmLabel: "Delete group",
                            path: `${base}/groups/${group.id}`,
                          })
                        }
                      >
                        Delete
                      </button>
                    </div>
                  ) : null}
                </article>
              ))}
              {groups.data?.length === 0 ? <p>No groups yet.</p> : null}
            </div>
          </article>
          {admin ? (
            <article className="bin-workbench-card">
              <h3>{groupId ? "Edit group" : "Create a group"}</h3>
              <form
                className="bin-form"
                onSubmit={(event) => {
                  event.preventDefault();
                  void (async () => {
                    const result = await run(
                      `${base}/groups${groupId ? `/${groupId}` : ""}`,
                      groupId ? "PUT" : "POST",
                      {
                        name: groupName,
                        kind: groupKind,
                        user_ids: groupUsers,
                        expected_user_ids: groupId
                          ? originalGroupUsers
                          : undefined,
                      },
                    );
                    if (result) {
                      setGroupId(null);
                      setGroupName("");
                      setGroupUsers([]);
                      setNotice("Group saved.");
                    }
                  })();
                }}
              >
                <label>
                  Group name
                  <input
                    required
                    maxLength={120}
                    value={groupName}
                    onChange={(event) => setGroupName(event.target.value)}
                    placeholder="Example: Engineering"
                  />
                </label>
                <label>
                  Type
                  <select
                    value={groupKind}
                    onChange={(event) =>
                      setGroupKind(event.target.value as typeof groupKind)
                    }
                  >
                    <option value="department">Department</option>
                    <option value="project">Project</option>
                  </select>
                </label>
                <fieldset className="company-checklist">
                  <legend>Members (current page)</legend>
                  {members.data?.map((member) => (
                    <label key={member.id}>
                      <input
                        type="checkbox"
                        checked={groupUsers.includes(member.user_id)}
                        onChange={(event) =>
                          setGroupUsers((value) =>
                            event.target.checked
                              ? [...value, member.user_id]
                              : value.filter((id) => id !== member.user_id),
                          )
                        }
                      />
                      {member.email ?? member.user_id.slice(0, 8)}
                    </label>
                  ))}
                </fieldset>
                <p className="bin-panel-copy">
                  Existing selections on other member pages are retained. Use
                  People to browse additional pages.
                </p>
                <div className="company-row-actions">
                  <button
                    className="bins-primary-button"
                    disabled={mutation.isPending || !groupName.trim()}
                  >
                    Save group
                  </button>
                  {groupId ? (
                    <button
                      type="button"
                      onClick={() => {
                        setGroupId(null);
                        setGroupName("");
                        setGroupUsers([]);
                      }}
                    >
                      Cancel edit
                    </button>
                  ) : null}
                </div>
              </form>
            </article>
          ) : null}
        </div>
      ) : null}
      {workspace && tab === "Activity" && admin ? (
        <>
          <h3>Workspace activity</h3>
          <p className="bin-panel-copy">
            Membership, invitations, groups, bin sharing, and agent (MCP &amp; A2A) audit events.
            Document contents and invitation tokens are excluded.
          </p>
          <div className="company-row-actions" role="group" aria-label="Filter activity by actor">
            {(
              [
                { value: "all", label: "All activity" },
                { value: "agent", label: "Agent (MCP & A2A)" },
                { value: "user", label: "User actions" },
              ] as const
            ).map((option) => (
              <button
                key={option.value}
                type="button"
                className={
                  activityActorFilter === option.value ? "bins-primary-button" : undefined
                }
                aria-pressed={activityActorFilter === option.value}
                onClick={() => {
                  setActivityActorFilter(option.value);
                  setActivityOffset(0);
                }}
              >
                {option.label}
              </button>
            ))}
          </div>
          {activity.error ? <p role="alert">{activity.error.message}</p> : null}
          <div className="company-list">
            {activity.data?.map((event) => (
              <article key={event.id}>
                <div>
                  <strong>
                    {event.action.replace(/\./g, " ").replace(/_/g, " ")}
                  </strong>
                  <p>
                    {new Date(event.created_at).toLocaleString()} · Actor{" "}
                    {event.actor_id?.slice(0, 8) ?? "removed"}
                  </p>
                </div>
              </article>
            ))}
          </div>
          <div className="company-row-actions">
            <button
              disabled={!activityOffset}
              onClick={() =>
                setActivityOffset((value) => Math.max(0, value - 50))
              }
            >
              Previous
            </button>
            <button
              disabled={(activity.data?.length ?? 0) < 50}
              onClick={() => setActivityOffset((value) => value + 50)}
            >
              Older activity
            </button>
          </div>
        </>
      ) : null}
        </div>
      </div>
      <ConfirmDialog
        open={confirmAction !== null}
        title={confirmAction?.title ?? ""}
        description={confirmAction?.description ?? ""}
        confirmLabel={confirmAction?.confirmLabel ?? "Confirm"}
        destructive
        pending={mutation.isPending}
        onCancel={() => setConfirmAction(null)}
        onConfirm={() => {
          if (!confirmAction) return;
          const targetPath = confirmAction.path;
          setConfirmAction(null);
          void run(targetPath, "DELETE");
        }}
      />
    </section>
  );
}
