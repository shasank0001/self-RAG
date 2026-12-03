import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type { MemoryKind, MemoryRecord } from "@/types/memoriesAndDigests";

export function MemoriesPanel() {
  const client = useQueryClient();
  const { workspace } = useWorkspace();
  const workspaceKey = workspace?.id ?? "personal";

  const [kindFilter, setKindFilter] = useState<"" | MemoryKind>("");
  const [newKind, setNewKind] = useState<MemoryKind>("semantic");
  const [newContent, setNewContent] = useState("");
  const [notice, setNotice] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<MemoryRecord | null>(null);

  const memoriesQuery = useQuery({
    queryKey: ["memories", workspaceKey, kindFilter],
    queryFn: () =>
      apiFetch<MemoryRecord[]>(
        kindFilter ? `/api/v1/memories?kind=${kindFilter}` : "/api/v1/memories",
      ),
  });

  const createMutation = useMutation({
    mutationFn: (body: { kind: MemoryKind; content: string }) =>
      apiFetch<MemoryRecord>("/api/v1/memories", { method: "POST", body }),
    onSuccess: () => {
      setNewContent("");
      setNotice("Memory saved.");
      void client.invalidateQueries({ queryKey: ["memories", workspaceKey] });
    },
  });

  const toggleMutation = useMutation({
    mutationFn: ({ id, enabled }: { id: string; enabled: boolean }) =>
      apiFetch<MemoryRecord>(`/api/v1/memories/${id}`, { method: "PATCH", body: { enabled } }),
    onSuccess: () => {
      setNotice("Memory updated.");
      void client.invalidateQueries({ queryKey: ["memories", workspaceKey] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(`/api/v1/memories/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setNotice("Memory deleted.");
      void client.invalidateQueries({ queryKey: ["memories", workspaceKey] });
    },
    onSettled: () => {
      setConfirmDelete(null);
    },
  });

  useEffect(() => {
    setKindFilter("");
    setNewKind("semantic");
    setNewContent("");
    setNotice("");
    setConfirmDelete(null);
    createMutation.reset();
    toggleMutation.reset();
    deleteMutation.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceKey]);

  const clearErrors = () => {
    createMutation.reset();
    toggleMutation.reset();
    deleteMutation.reset();
  };

  const activeError =
    createMutation.error || toggleMutation.error || deleteMutation.error || memoriesQuery.error;

  const onCreate = (event: FormEvent) => {
    event.preventDefault();
    setNotice("");
    clearErrors();
    const trimmed = newContent.trim();
    if (trimmed.length < 3) return;
    createMutation.mutate({ kind: newKind, content: trimmed });
  };

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <div className="connector-run-head">
          <h3>Stored memories</h3>
          <label className="sr-only" htmlFor="memory-kind-filter">
            Filter memories by kind
          </label>
          <select
            id="memory-kind-filter"
            value={kindFilter}
            onChange={(event) => setKindFilter(event.target.value as "" | MemoryKind)}
          >
            <option value="">All kinds</option>
            <option value="semantic">Semantic (facts &amp; preferences)</option>
            <option value="episodic">Episodic (session notes)</option>
          </select>
        </div>
        <p className="bin-panel-copy">
          Enabled memories are recalled automatically during chat turns within this workspace and
          never shared across workspaces.
        </p>

        {activeError ? (
          <p className="bins-inline-error" role="alert">
            {activeError.message}
          </p>
        ) : null}
        {notice ? (
          <p className="company-notice" role="status">
            {notice}
          </p>
        ) : null}

        {memoriesQuery.isLoading ? <p>Loading memories…</p> : null}
        <div className="connector-list">
          {memoriesQuery.data?.map((mem, idx) => (
            <article key={mem.id} className="connector-card">
              <div className="connector-run-head">
                <strong>
                  {mem.kind === "semantic" ? "Semantic" : "Episodic"}
                </strong>
                <span className="connector-meta">
                  {mem.enabled ? "Enabled" : "Paused"}
                </span>
              </div>
              <p className="connector-meta" style={{ color: "var(--text)" }}>
                {mem.content}
              </p>
              <div className="connector-actions">
                <button
                  type="button"
                  disabled={toggleMutation.isPending}
                  onClick={() => {
                    setNotice("");
                    clearErrors();
                    toggleMutation.mutate({ id: mem.id, enabled: !mem.enabled });
                  }}
                >
                  {mem.enabled ? "Pause" : "Enable"}
                </button>
                <button
                  type="button"
                  className="company-danger"
                  aria-label={`Delete memory ${idx + 1}`}
                  disabled={deleteMutation.isPending}
                  onClick={() => {
                    setNotice("");
                    clearErrors();
                    setConfirmDelete(mem);
                  }}
                >
                  Delete
                </button>
              </div>
            </article>
          ))}
          {memoriesQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">
              No memories stored in this workspace yet. Add a preference on the right or mention
              &ldquo;Remember that…&rdquo; in chat.
            </p>
          ) : null}
        </div>
      </article>

      <article className="bin-workbench-card">
        <h3>Add a memory</h3>
        <p className="bin-panel-copy">
          Store persistent facts or response preferences (e.g. stack versions or output format).
          Secrets and API tokens are automatically rejected.
        </p>
        <form className="bin-form" onSubmit={onCreate}>
          <label>
            Memory type
            <select
              aria-label="Memory type"
              value={newKind}
              onChange={(event) => setNewKind(event.target.value as MemoryKind)}
            >
              <option value="semantic">Semantic (preference or fact)</option>
              <option value="episodic">Episodic (session note)</option>
            </select>
          </label>
          <label>
            Content
            <textarea
              rows={3}
              required
              minLength={3}
              maxLength={500}
              value={newContent}
              onChange={(event) => setNewContent(event.target.value)}
              placeholder="Example: Always include Postgres SQL examples when explaining schema changes."
            />
          </label>
          <button
            type="submit"
            className="bins-primary-button"
            disabled={createMutation.isPending || newContent.trim().length < 3}
          >
            {createMutation.isPending ? "Saving…" : "Save memory"}
          </button>
        </form>
      </article>

      <ConfirmDialog
        open={confirmDelete !== null}
        title="Delete this memory?"
        description="This memory will be permanently removed and will no longer be recalled in chat."
        confirmLabel="Delete memory"
        destructive
        pending={deleteMutation.isPending}
        onCancel={() => setConfirmDelete(null)}
        onConfirm={() => {
          if (!confirmDelete) return;
          setNotice("");
          deleteMutation.mutate(confirmDelete.id);
        }}
      />
    </div>
  );
}
