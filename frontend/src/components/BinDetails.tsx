import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { SourcePreviewDrawer } from "@/components/SourcePreviewDrawer";
import { useDeleteBin, useIngestBinText, useUpdateBin } from "@/hooks/useBins";
import { apiDownload, apiFetch, apiUpload } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type { BinRecord, DocumentRecord } from "@/types/chat";
import type { Group, Member } from "@/types/workspace";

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
  const [pendingConfirm, setPendingConfirm] = useState<
    "discard-access" | "transfer-ownership" | null
  >(null);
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
      await Promise.all([
        client.invalidateQueries({ queryKey: ["bin-access", bin.id] }),
        client.invalidateQueries({ queryKey: ["bins"] }),
      ]);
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
      await Promise.all([
        client.invalidateQueries({ queryKey: ["bin-access", bin.id] }),
        client.invalidateQueries({ queryKey: ["bins"] }),
      ]);
      setNotice("Ownership transferred.");
    },
    onSettled: () => {
      setPendingConfirm(null);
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
        <button onClick={() => setPendingConfirm("discard-access")}>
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
            onClick={() => setPendingConfirm("transfer-ownership")}
          >
            Transfer ownership
          </button>
        </div>
      </div>
      <ConfirmDialog
        open={pendingConfirm === "discard-access"}
        title="Discard unsaved access changes?"
        description="Your edits to bin visibility and access grants will be replaced with the latest server version."
        confirmLabel="Discard and reload"
        onCancel={() => setPendingConfirm(null)}
        onConfirm={() => {
          setPendingConfirm(null);
          setDirty(false);
          save.reset();
          void access.refetch();
        }}
      />
      <ConfirmDialog
        open={pendingConfirm === "transfer-ownership"}
        title={`Transfer ownership of ${bin.title}?`}
        description="You may lose access to this bin if it is private. Uploaded documents keep their original contributor attribution."
        confirmLabel="Transfer ownership"
        destructive
        pending={transfer.isPending}
        onCancel={() => setPendingConfirm(null)}
        onConfirm={() => transfer.mutate()}
      />
    </div>
  );
}

export function BinDetails({ bin }: { bin: BinRecord }) {
  const client = useQueryClient();
  const [tab, setTab] = useState("Documents");
  const [offset, setOffset] = useState(0);
  const [previewItemId, setPreviewItemId] = useState<string | null>(null);
  const [deletingDoc, setDeletingDoc] = useState<DocumentRecord | null>(null);
  const [replacingDoc, setReplacingDoc] = useState<DocumentRecord | null>(null);
  const [replaceFile, setReplaceFile] = useState<File | null>(null);
  const [changeNote, setChangeNote] = useState("");
  const [docNotice, setDocNotice] = useState("");

  // Paste text ingestion state
  const [pasteSourceName, setPasteSourceName] = useState("");
  const [pasteText, setPasteText] = useState("");

  // Bin rename / settings / delete state
  const [editTitle, setEditTitle] = useState(bin.title);
  const [editDescription, setEditDescription] = useState(bin.description ?? "");
  const [editContextual, setEditContextual] = useState(
    Boolean(bin.contextual_retrieval_enabled),
  );
  const [confirmDeleteBin, setConfirmDeleteBin] = useState(false);

  useEffect(() => {
    setEditTitle(bin.title);
    setEditDescription(bin.description ?? "");
    setEditContextual(Boolean(bin.contextual_retrieval_enabled));
    setConfirmDeleteBin(false);
    setDocNotice("");
  }, [bin.id, bin.title, bin.description, bin.contextual_retrieval_enabled]);

  const updateBin = useUpdateBin();
  const deleteBin = useDeleteBin();
  const ingestBinText = useIngestBinText();

  const documents = useQuery({
    queryKey: ["documents", bin.id, offset],
    queryFn: () =>
      apiFetch<DocumentRecord[]>(
        `/api/v1/bins/${bin.id}/documents?offset=${offset}`,
      ),
    refetchInterval: (query) =>
      query.state.data?.some((item) =>
        ["queued", "running"].includes(item.status),
      )
        ? 3000
        : false,
  });
  const download = useMutation({
    mutationFn: (item: DocumentRecord) =>
      apiDownload(
        `/api/v1/bins/${bin.id}/documents/${item.id}/download`,
        item.name,
      ),
  });
  const removeDocument = useMutation({
    mutationFn: (item: DocumentRecord) =>
      apiFetch<void>(`/api/v1/bins/${bin.id}/documents/${item.id}`, {
        method: "DELETE",
      }),
    onSuccess: async (_data, item) => {
      if (previewItemId === item.id) setPreviewItemId(null);
      setDocNotice(`Deleted ${item.name}.`);
      await client.invalidateQueries({ queryKey: ["documents", bin.id] });
    },
    onSettled: () => {
      setDeletingDoc(null);
    },
  });
  const replaceDocument = useMutation({
    mutationFn: async ({
      item,
      file,
      note,
    }: {
      item: DocumentRecord;
      file: File;
      note: string;
    }) => {
      const formData = new FormData();
      formData.append("file", file);
      if (note.trim()) formData.append("change_note", note.trim());
      return apiUpload<{ version: number }>(
        `/api/v1/bins/${bin.id}/documents/${item.id}/replace`,
        formData,
      );
    },
    onSuccess: async (result, vars) => {
      setReplacingDoc(null);
      setReplaceFile(null);
      setChangeNote("");
      setDocNotice(
        `Queued replacement v${result.version} for ${vars.item.name}.`,
      );
      await Promise.all([
        client.invalidateQueries({ queryKey: ["documents", bin.id] }),
        client.invalidateQueries({
          queryKey: ["document-preview", bin.id, vars.item.id],
        }),
      ]);
    },
  });

  const handleReplaceSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (!replacingDoc || !replaceFile) return;
    setDocNotice("");
    replaceDocument.mutate({
      item: replacingDoc,
      file: replaceFile,
      note: changeNote,
    });
  };

  const docError =
    documents.error ??
    download.error ??
    removeDocument.error ??
    replaceDocument.error;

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
        {bin.can_edit !== false ? (
          <button
            className={tab === "Paste text" ? "active" : ""}
            aria-pressed={tab === "Paste text"}
            onClick={() => setTab("Paste text")}
          >
            Paste text
          </button>
        ) : null}
        {bin.can_edit !== false || bin.can_manage !== false ? (
          <button
            className={tab === "Settings" ? "active" : ""}
            aria-pressed={tab === "Settings"}
            onClick={() => setTab("Settings")}
          >
            Bin settings
          </button>
        ) : null}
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
          {docError ? (
            <p role="alert" className="bins-inline-error">
              {docError.message}
            </p>
          ) : null}
          {docNotice ? (
            <p role="status" className="company-notice">
              {docNotice}
            </p>
          ) : null}
          {replacingDoc && bin.can_edit ? (
            <form className="doc-replace-panel" onSubmit={handleReplaceSubmit}>
              <div className="doc-replace-header">
                <strong>
                  Replace {replacingDoc.name} (v{replacingDoc.version ?? 1})
                </strong>
                <button
                  type="button"
                  onClick={() => {
                    setReplacingDoc(null);
                    setReplaceFile(null);
                    setChangeNote("");
                    replaceDocument.reset();
                  }}
                >
                  Cancel
                </button>
              </div>
              <label>
                Replacement file
                <input
                  key={replacingDoc.id}
                  type="file"
                  accept=".pdf,.docx,.pptx,.xlsx,.csv,.html,.htm,.json,.txt,.md,.markdown"
                  required
                  onChange={(event) =>
                    setReplaceFile(event.target.files?.[0] ?? null)
                  }
                />
              </label>
              <label>
                Change note (optional)
                <input
                  type="text"
                  maxLength={500}
                  value={changeNote}
                  placeholder="Describe what changed in this version"
                  onChange={(event) => setChangeNote(event.target.value)}
                />
              </label>
              <div className="company-row-actions">
                <button
                  type="submit"
                  className="bins-primary-button"
                  disabled={!replaceFile || replaceDocument.isPending}
                >
                  {replaceDocument.isPending
                    ? "Uploading…"
                    : "Upload replacement"}
                </button>
              </div>
            </form>
          ) : null}
          {!documents.error ? (
            <div className="company-list">
              {documents.data?.map((item) => (
                <article key={item.id}>
                  <div>
                    <div className="doc-title-row">
                      <strong>{item.name}</strong>
                      <span className="doc-version-badge">
                        v{item.version ?? 1}
                      </span>
                    </div>
                    <p>
                      {item.status} · Added{" "}
                      {new Date(item.created_at).toLocaleDateString()} ·
                      Contributor {item.uploaded_by.slice(0, 8)}
                    </p>
                    {item.change_note ? (
                      <p className="doc-change-note-inline">{item.change_note}</p>
                    ) : null}
                    {item.last_error ? (
                      <p className="bins-inline-error">{item.last_error}</p>
                    ) : null}
                  </div>
                  <div className="company-row-actions">
                    <button
                      type="button"
                      onClick={() => setPreviewItemId(item.id)}
                    >
                      Preview
                    </button>
                    <button
                      type="button"
                      disabled={download.isPending}
                      onClick={() => download.mutate(item)}
                    >
                      Download
                    </button>
                    {bin.can_edit ? (
                      <>
                        <button
                          type="button"
                          onClick={() => {
                            setReplacingDoc(item);
                            setReplaceFile(null);
                            setChangeNote("");
                            setDocNotice("");
                            replaceDocument.reset();
                          }}
                        >
                          Replace
                        </button>
                        <button
                          type="button"
                          className="company-danger"
                          disabled={removeDocument.isPending}
                          onClick={() => {
                            setDocNotice("");
                            setDeletingDoc(item);
                          }}
                        >
                          Delete
                        </button>
                      </>
                    ) : null}
                  </div>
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
      {tab === "Paste text" && bin.can_edit !== false ? (
        <form
          className="bin-form bin-paste-form"
          onSubmit={(event) => {
            event.preventDefault();
            if (!pasteText.trim()) return;
            setDocNotice("");
            ingestBinText.mutate(
              {
                binId: bin.id,
                text: pasteText.trim(),
                sourceName: pasteSourceName.trim() || undefined,
              },
              {
                onSuccess: () => {
                  setPasteSourceName("");
                  setPasteText("");
                  setDocNotice("Pasted text queued for ingestion.");
                  setTab("Documents");
                },
              },
            );
          }}
        >
          {ingestBinText.error ? (
            <p role="alert" className="bins-inline-error">
              {ingestBinText.error.message}
            </p>
          ) : null}
          <label>
            Document title (optional)
            <input
              type="text"
              maxLength={255}
              value={pasteSourceName}
              onChange={(event) => setPasteSourceName(event.target.value)}
              placeholder="e.g. Incident Runbook Notes"
            />
          </label>
          <label>
            Text or Markdown content
            <textarea
              rows={8}
              required
              value={pasteText}
              onChange={(event) => setPasteText(event.target.value)}
              placeholder="Paste notes, RFC excerpts, or Markdown directly into this bin…"
            />
          </label>
          <button
            type="submit"
            className="bins-primary-button"
            disabled={!pasteText.trim() || ingestBinText.isPending}
          >
            {ingestBinText.isPending ? "Queueing…" : "Ingest pasted text"}
          </button>
        </form>
      ) : null}
      {tab === "Settings" ? (
        <div className="bin-settings-panel">
          {updateBin.error || deleteBin.error ? (
            <p role="alert" className="bins-inline-error">
              {(updateBin.error ?? deleteBin.error)?.message}
            </p>
          ) : null}
          {docNotice ? (
            <p role="status" className="company-notice">
              {docNotice}
            </p>
          ) : null}
          <form
            className="bin-form"
            onSubmit={(event) => {
              event.preventDefault();
              if (!editTitle.trim()) return;
              setDocNotice("");
              updateBin.mutate(
                {
                  binId: bin.id,
                  title: editTitle.trim(),
                  description: editDescription.trim() || null,
                  contextual_retrieval_enabled: editContextual,
                },
                {
                  onSuccess: () => {
                    setDocNotice("Bin settings updated.");
                  },
                },
              );
            }}
          >
            <label>
              Bin name
              <input
                aria-label="Edit bin name"
                type="text"
                required
                maxLength={80}
                value={editTitle}
                onChange={(event) => setEditTitle(event.target.value)}
              />
            </label>
            <label>
              Description
              <textarea
                aria-label="Edit bin description"
                rows={3}
                maxLength={240}
                value={editDescription}
                onChange={(event) => setEditDescription(event.target.value)}
              />
            </label>
            <label className="bin-checkbox-label">
              <input
                type="checkbox"
                checked={editContextual}
                onChange={(event) => setEditContextual(event.target.checked)}
              />
              <span>
                Enable Contextual Retrieval (prepends LLM document summary to
                new chunks at ingest)
              </span>
            </label>
            <div className="company-row-actions">
              <button
                type="submit"
                className="bins-primary-button"
                disabled={!editTitle.trim() || updateBin.isPending}
              >
                {updateBin.isPending ? "Saving…" : "Save bin"}
              </button>
              {bin.can_manage !== false ? (
                <button
                  type="button"
                  className="company-danger"
                  disabled={deleteBin.isPending}
                  onClick={() => setConfirmDeleteBin(true)}
                >
                  Delete bin
                </button>
              ) : null}
            </div>
          </form>
        </div>
      ) : null}
      {tab === "Access" && bin.can_manage && bin.workspace_id ? (
        <BinAccess bin={bin} />
      ) : null}
      <SourcePreviewDrawer
        binId={previewItemId ? bin.id : null}
        itemId={previewItemId}
        onClose={() => setPreviewItemId(null)}
      />
      <ConfirmDialog
        open={deletingDoc !== null}
        title={`Delete ${deletingDoc?.name ?? "document"}?`}
        description="This removes the document, its version history, and its indexed chunks from search. This action cannot be undone."
        confirmLabel="Delete document"
        destructive
        pending={removeDocument.isPending}
        onCancel={() => setDeletingDoc(null)}
        onConfirm={() => {
          if (deletingDoc) removeDocument.mutate(deletingDoc);
        }}
      />
      <ConfirmDialog
        open={confirmDeleteBin}
        title={`Delete bin "${bin.title}"?`}
        description="This permanently deletes the bin, all of its documents, and every indexed vector chunk. This action cannot be undone."
        confirmLabel="Delete bin"
        destructive
        pending={deleteBin.isPending}
        onCancel={() => setConfirmDeleteBin(false)}
        onConfirm={() => {
          deleteBin.mutate(bin.id, {
            onSettled: () => {
              setConfirmDeleteBin(false);
            },
          });
        }}
      />
    </section>
  );
}
