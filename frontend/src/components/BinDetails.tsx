import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { apiDownload, apiFetch } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type { BinRecord } from "@/types/chat";
import type { Group, Member } from "@/pages/SettingsPage";

type Grant = {
  user_id: string | null;
  group_id: string | null;
  role: "viewer" | "editor";
};
type Access = {
  visibility: "private" | "workspace" | "restricted";
  grants: Grant[];
  updated_at: string;
};
type Document = {
  id: string;
  name: string;
  uploaded_by: string;
  created_at: string;
  chunk_count: number;
  status: string;
  last_error: string | null;
};

function BinAccess({ bin }: { bin: BinRecord }) {
  const { workspace } = useWorkspace();
  const client = useQueryClient();
  const access = useQuery({
    queryKey: ["bin-access", bin.id],
    queryFn: () => apiFetch<Access>(`/api/v1/bins/${bin.id}/access`),
  });
  const members = useQuery({
    queryKey: ["sharing-members"],
    queryFn: () =>
      apiFetch<Member[]>(
        `/api/v1/workspaces/${workspace?.id}/members?limit=500`,
      ),
  });
  const groups = useQuery({
    queryKey: ["groups"],
    queryFn: () =>
      apiFetch<Group[]>(`/api/v1/workspaces/${workspace?.id}/groups`),
  });
  const [visibility, setVisibility] = useState<Access["visibility"]>(
    bin.visibility ?? "private",
  );
  const [grants, setGrants] = useState<Grant[]>([]);
  const [dirty, setDirty] = useState(false);
  const [revision, setRevision] = useState<string | null>(null);
  const [principal, setPrincipal] = useState("");
  const [notice, setNotice] = useState("");
  const [newOwner, setNewOwner] = useState("");
  useEffect(() => {
    if (access.data && !dirty) {
      setVisibility(access.data.visibility);
      setGrants(access.data.grants);
      setRevision(access.data.updated_at);
    }
  }, [access.data, dirty]);
  const save = useMutation({
    mutationFn: () =>
      apiFetch(`/api/v1/bins/${bin.id}/access`, {
        method: "PUT",
        body: {
          visibility,
          grants: visibility === "restricted" ? grants : [],
          expected_updated_at: revision,
        },
      }),
    onSuccess: async () => {
      setDirty(false);
      setNotice("Access updated.");
      await client.invalidateQueries();
    },
  });
  const transfer = useMutation({
    mutationFn: () =>
      apiFetch(`/api/v1/bins/${bin.id}/ownership`, {
        method: "PUT",
        body: { user_id: newOwner },
      }),
    onSuccess: async () => {
      setNewOwner("");
      await client.invalidateQueries();
      setNotice("Ownership transferred.");
    },
  });
  const error =
    transfer.error ??
    access.error ??
    members.error ??
    groups.error ??
    save.error;
  return (
    <div className="company-sharing">
      <h4>Who can use this bin?</h4>
      {error ? (
        <p role="alert" className="bins-inline-error">
          {error.message}
        </p>
      ) : null}
      <label>
        Visibility
        <select
          value={visibility}
          onChange={(event) => {
            setVisibility(event.target.value as Access["visibility"]);
            setDirty(true);
            setNotice("");
          }}
        >
          <option value="private">Private — bin owner only</option>
          <option value="workspace">Company — all members</option>
          <option value="restricted">
            Restricted — selected people and groups
          </option>
        </select>
      </label>
      <p className="bin-panel-copy">
        {visibility === "private"
          ? "Only the owner can read this bin. Administrators cannot read private bins."
          : visibility === "workspace"
            ? "Everyone in this company can read. Workspace editors, admins, and owners can add documents."
            : "Only the owner, selected people and groups, and company administrators can read this bin."}{" "}
        Workspace viewers remain read-only.
      </p>
      {visibility === "restricted" ? (
        <>
          <div className="company-inline-form">
            <label>
              Add access
              <select
                value={principal}
                onChange={(event) => setPrincipal(event.target.value)}
              >
                <option value="">Choose a person or group</option>
                <optgroup label="People">
                  {members.data?.map((member) => (
                    <option
                      key={member.user_id}
                      value={`user:${member.user_id}`}
                    >
                      {member.email ?? member.user_id.slice(0, 8)} (
                      {member.role})
                    </option>
                  ))}
                </optgroup>
                <optgroup label="Departments & projects">
                  {groups.data?.map((group) => (
                    <option key={group.id} value={`group:${group.id}`}>
                      {group.name}
                    </option>
                  ))}
                </optgroup>
              </select>
            </label>
            <button
              disabled={!principal}
              onClick={() => {
                const [type, id] = principal.split(":");
                if (
                  !grants.some(
                    (grant) => grant.user_id === id || grant.group_id === id,
                  )
                ) {
                  setGrants((value) => [
                    ...value,
                    {
                      user_id: type === "user" ? id : null,
                      group_id: type === "group" ? id : null,
                      role: "viewer",
                    },
                  ]);
                  setDirty(true);
                }
                setPrincipal("");
              }}
            >
              Add
            </button>
          </div>
          <div className="company-list">
            {grants.map((grant, index) => (
              <article key={grant.user_id ?? grant.group_id}>
                <span>
                  {grant.user_id
                    ? (members.data?.find(
                        (member) => member.user_id === grant.user_id,
                      )?.email ?? `Member ${grant.user_id.slice(0, 8)}`)
                    : (groups.data?.find((group) => group.id === grant.group_id)
                        ?.name ?? "Group")}
                </span>
                <div className="company-row-actions">
                  <label>
                    <span className="sr-only">Permission</span>
                    <select
                      value={grant.role}
                      onChange={(event) => {
                        setGrants((value) =>
                          value.map((item, at) =>
                            at === index
                              ? {
                                  ...item,
                                  role: event.target.value as Grant["role"],
                                }
                              : item,
                          ),
                        );
                        setDirty(true);
                      }}
                    >
                      <option value="viewer">Can read</option>
                      <option value="editor">Can contribute</option>
                    </select>
                  </label>
                  <button
                    onClick={() => {
                      setGrants((value) =>
                        value.filter((_, at) => at !== index),
                      );
                      setDirty(true);
                    }}
                  >
                    Remove
                  </button>
                </div>
              </article>
            ))}
          </div>
          {members.data?.length === 500 ? (
            <p>
              Showing the first 500 members. Use a department or project to
              share with larger teams.
            </p>
          ) : null}
        </>
      ) : null}
      <button
        className="bins-primary-button"
        disabled={!dirty || save.isPending || !access.data}
        onClick={() => save.mutate()}
      >
        {save.isPending ? "Saving…" : "Save access"}
      </button>
      {dirty ? (
        <button
          onClick={() => {
            if (window.confirm("Discard unsaved access changes and reload?")) {
              setDirty(false);
              save.reset();
              void access.refetch();
            }
          }}
        >
          Reload access
        </button>
      ) : null}
      {notice ? <p role="status">{notice}</p> : null}
      <div className="company-ownership">
        <h4>Bin owner</h4>
        <p className="bin-panel-copy">
          {members.data?.find((member) => member.user_id === bin.user_id)
            ?.email ?? `Member ${bin.user_id.slice(0, 8)}`}
          . Transfer responsibility to another contributor. Uploaded documents
          keep their original contributor attribution.
        </p>
        <div className="company-inline-form">
          <label>
            New owner
            <select
              value={newOwner}
              onChange={(event) => setNewOwner(event.target.value)}
            >
              <option value="">Choose a contributor</option>
              {members.data
                ?.filter(
                  (member) =>
                    member.role !== "viewer" && member.user_id !== bin.user_id,
                )
                .map((member) => (
                  <option key={member.user_id} value={member.user_id}>
                    {member.email ?? member.user_id.slice(0, 8)}
                  </option>
                ))}
            </select>
          </label>
          <button
            disabled={!newOwner || transfer.isPending}
            onClick={() => {
              if (
                window.confirm(
                  `Transfer ownership of ${bin.title}? You may lose access if it is private.`,
                )
              )
                transfer.mutate();
            }}
          >
            Transfer ownership
          </button>
        </div>
      </div>
    </div>
  );
}

export function BinDetails({ bin }: { bin: BinRecord }) {
  const [tab, setTab] = useState("Documents");
  const [offset, setOffset] = useState(0);
  const documents = useQuery({
    queryKey: ["documents", bin.id, offset],
    queryFn: () =>
      apiFetch<Document[]>(`/api/v1/bins/${bin.id}/documents?offset=${offset}`),
    refetchInterval: (query) =>
      query.state.data?.some((item) =>
        ["queued", "running"].includes(item.status),
      )
        ? 3000
        : false,
  });
  const download = useMutation({
    mutationFn: (item: Document) =>
      apiDownload(
        `/api/v1/bins/${bin.id}/documents/${item.id}/download`,
        item.name,
      ),
  });
  return (
    <section className="bins-section bin-details">
      <div className="bins-section-heading">
        <div>
          <span className="bin-step-kicker">Selected bin</span>
          <h3>{bin.title}</h3>
        </div>
        <span>{bin.can_edit ? "Can contribute" : "Read only"}</span>
      </div>
      <p className="bin-panel-copy">
        {bin.description ??
          "Documents in this collection are available when you select the bin in chat."}
      </p>
      <div className="company-tabs">
        <button
          className={tab === "Documents" ? "active" : ""}
          aria-pressed={tab === "Documents"}
          onClick={() => setTab("Documents")}
        >
          Documents
        </button>
        {bin.workspace_id && bin.can_manage ? (
          <button
            className={tab === "Access" ? "active" : ""}
            aria-pressed={tab === "Access"}
            onClick={() => setTab("Access")}
          >
            Access
          </button>
        ) : null}
      </div>
      {tab === "Documents" ? (
        <>
          {documents.isLoading ? <p>Loading documents…</p> : null}
          {documents.error || download.error ? (
            <p role="alert" className="bins-inline-error">
              {(documents.error ?? download.error)?.message}
            </p>
          ) : null}
          {!documents.error ? (
            <div className="company-list">
              {documents.data?.map((item) => (
                <article key={item.id}>
                  <div>
                    <strong>{item.name}</strong>
                    <p>
                      {item.status} · Added{" "}
                      {new Date(item.created_at).toLocaleDateString()} ·
                      Contributor {item.uploaded_by.slice(0, 8)}
                    </p>
                    {item.last_error ? (
                      <p className="bins-inline-error">{item.last_error}</p>
                    ) : null}
                  </div>
                  <button
                    disabled={download.isPending}
                    onClick={() => download.mutate(item)}
                  >
                    Download
                  </button>
                </article>
              ))}
            </div>
          ) : null}
          {documents.data?.length === 0 ? (
            <div className="bins-empty-state">
              <strong>No documents yet</strong>
              <p>
                {bin.can_edit
                  ? "Choose files in the upload panel below to get started."
                  : "A contributor can add documents to this bin."}
              </p>
            </div>
          ) : null}
          <div className="company-row-actions">
            <button
              disabled={!offset}
              onClick={() => setOffset((value) => Math.max(0, value - 50))}
            >
              Previous
            </button>
            <button
              disabled={(documents.data?.length ?? 0) < 50}
              onClick={() => setOffset((value) => value + 50)}
            >
              More documents
            </button>
          </div>
        </>
      ) : null}
      {tab === "Access" && bin.can_manage && bin.workspace_id ? (
        <BinAccess bin={bin} />
      ) : null}
    </section>
  );
}
