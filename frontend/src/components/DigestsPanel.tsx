import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { MessageContent } from "@/components/MessageContent";
import { SourcePreviewDrawer } from "@/components/SourcePreviewDrawer";
import { useBins } from "@/hooks/useBins";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type {
  DigestCadence,
  DigestRunRecord,
  DigestScheduleRecord,
} from "@/types/memoriesAndDigests";

export function DigestsPanel() {
  const client = useQueryClient();
  const { workspace } = useWorkspace();
  const workspaceKey = workspace?.id ?? "personal";
  const canCreate = !workspace || workspace.role !== "viewer";
  const binsQuery = useBins();
  const bins = binsQuery.data ?? [];

  const schedulesQuery = useQuery({
    queryKey: ["digest-schedules", workspaceKey],
    queryFn: () => apiFetch<DigestScheduleRecord[]>("/api/v1/digests/schedules"),
  });

  const runsQuery = useQuery({
    queryKey: ["digest-runs", workspaceKey],
    queryFn: () => apiFetch<DigestRunRecord[]>("/api/v1/digests/runs"),
    refetchInterval: (query) =>
      query.state.data?.some((r) => r.status === "queued" || r.status === "running")
        ? 3000
        : false,
  });

  const [name, setName] = useState("");
  const [binId, setBinId] = useState("");
  const [cadence, setCadence] = useState<DigestCadence>("daily");
  const [expandedRunId, setExpandedRunId] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<DigestScheduleRecord | null>(null);
  const [previewTarget, setPreviewTarget] = useState<{
    binId: string;
    itemId: string;
  } | null>(null);

  const createMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      apiFetch<DigestScheduleRecord>("/api/v1/digests/schedules", { method: "POST", body }),
    onSuccess: () => {
      setName("");
      setBinId("");
      setCadence("daily");
      setNotice("Digest schedule created.");
      void client.invalidateQueries({ queryKey: ["digest-schedules", workspaceKey] });
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Record<string, unknown> }) =>
      apiFetch<DigestScheduleRecord>(`/api/v1/digests/schedules/${id}`, { method: "PATCH", body }),
    onSuccess: () => {
      setNotice("Digest schedule updated.");
      void client.invalidateQueries({ queryKey: ["digest-schedules", workspaceKey] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(`/api/v1/digests/schedules/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setNotice("Digest schedule deleted.");
      void client.invalidateQueries({ queryKey: ["digest-schedules", workspaceKey] });
      void client.invalidateQueries({ queryKey: ["digest-runs", workspaceKey] });
    },
    onSettled: () => {
      setConfirmDelete(null);
    },
  });

  const runNowMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<DigestRunRecord>(`/api/v1/digests/schedules/${id}/run`, { method: "POST" }),
    onSuccess: () => {
      setNotice("Digest run queued.");
      void client.invalidateQueries({ queryKey: ["digest-schedules", workspaceKey] });
      void client.invalidateQueries({ queryKey: ["digest-runs", workspaceKey] });
    },
  });

  useEffect(() => {
    setName("");
    setBinId("");
    setCadence("daily");
    setExpandedRunId(null);
    setPreviewTarget(null);
    setNotice("");
    setConfirmDelete(null);
    createMutation.reset();
    updateMutation.reset();
    deleteMutation.reset();
    runNowMutation.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceKey]);

  const clearErrors = () => {
    createMutation.reset();
    updateMutation.reset();
    deleteMutation.reset();
    runNowMutation.reset();
  };

  const activeError =
    createMutation.error ||
    updateMutation.error ||
    deleteMutation.error ||
    runNowMutation.error ||
    schedulesQuery.error ||
    runsQuery.error;

  const onCreate = (event: FormEvent) => {
    event.preventDefault();
    setNotice("");
    clearErrors();
    const trimmed = name.trim();
    if (!trimmed) return;
    const validBin = binId && bins.some((b) => b.id === binId) ? binId : null;
    createMutation.mutate({
      name: trimmed,
      cadence,
      enabled: true,
      ...(validBin ? { bin_id: validBin } : {}),
    });
  };

  const exportMarkdown = (run: DigestRunRecord) => {
    const blob = new Blob([run.summary_markdown || ""], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `digest-${run.id.slice(0, 10)}.md`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <h3>Scheduled digests &amp; inbox</h3>
        <p className="bin-panel-copy">
          Generate daily or weekly summaries of newly added and updated documents across your bins,
          complete with version citations and Markdown export.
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

        <h4>Schedules</h4>
        {schedulesQuery.isLoading ? <p>Loading schedules…</p> : null}
        <div className="connector-list">
          {schedulesQuery.data?.map((sched) => (
            <article key={sched.id} className="connector-card">
              <div className="connector-run-head">
                <strong>{sched.name}</strong>
                <span className="connector-meta">
                  {sched.enabled
                    ? sched.cadence.charAt(0).toUpperCase() + sched.cadence.slice(1)
                    : "Paused"}
                </span>
              </div>
              <p className="connector-meta">
                Scope: {sched.bin_title ?? "All accessible bins"} ·{" "}
                {sched.last_run_at
                  ? `Last run: ${new Date(sched.last_run_at).toLocaleString()} (${sched.last_run_status ?? "completed"})`
                  : "Not run yet"}
              </p>
              {sched.can_manage !== false && canCreate ? (
                <div className="connector-actions">
                  <button
                    type="button"
                    className="bins-primary-button"
                    disabled={runNowMutation.isPending}
                    onClick={() => {
                      setNotice("");
                      clearErrors();
                      runNowMutation.mutate(sched.id);
                    }}
                  >
                    Run now
                  </button>
                  <button
                    type="button"
                    disabled={updateMutation.isPending}
                    onClick={() => {
                      setNotice("");
                      clearErrors();
                      updateMutation.mutate({
                        id: sched.id,
                        body: { enabled: !sched.enabled },
                      });
                    }}
                  >
                    {sched.enabled ? "Pause" : "Resume"}
                  </button>
                  <button
                    type="button"
                    className="company-danger"
                    aria-label={`Delete ${sched.name}`}
                    disabled={deleteMutation.isPending}
                    onClick={() => {
                      setNotice("");
                      clearErrors();
                      setConfirmDelete(sched);
                    }}
                  >
                    Delete
                  </button>
                </div>
              ) : null}
            </article>
          ))}
          {schedulesQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">No digest schedules yet.</p>
          ) : null}
        </div>

        <h4>Digest inbox</h4>
        {runsQuery.isLoading ? <p>Loading digests…</p> : null}
        <div className="connector-list">
          {runsQuery.data?.map((run) => {
            const expanded = expandedRunId === run.id;
            return (
              <article key={run.id} className="connector-card">
                <div className="connector-run-head">
                  <strong>{run.schedule_name ?? "Knowledge Digest"}</strong>
                  <span className="connector-meta">
                    {run.status} · {run.items_covered} doc{run.items_covered === 1 ? "" : "s"}
                  </span>
                </div>
                <p className="connector-meta">
                  {run.completed_at
                    ? new Date(run.completed_at).toLocaleString()
                    : run.created_at
                      ? new Date(run.created_at).toLocaleString()
                      : "Pending"}{" "}
                  · {run.trigger}
                </p>
                {run.error_message ? (
                  <p className="bins-inline-error">{run.error_message}</p>
                ) : null}
                {run.summary_markdown ? (
                  <div className="connector-actions">
                    <button
                      type="button"
                      aria-expanded={expanded}
                      onClick={() => setExpandedRunId(expanded ? null : run.id)}
                    >
                      {expanded ? "Hide digest" : "Read digest"}
                    </button>
                    <button type="button" onClick={() => exportMarkdown(run)}>
                      Export Markdown
                    </button>
                  </div>
                ) : null}
                {expanded && run.summary_markdown ? (
                  <div className="digest-markdown-body">
                    <MessageContent content={run.summary_markdown} />
                    {run.citations?.length ? (
                      <div className="digest-citations">
                        <p className="chat-sidebar-label">Cited sources</p>
                        <div className="digest-citation-pills">
                          {run.citations.map((cite, idx) => {
                            const canInspect = Boolean(cite.bin_id && cite.item_id);
                            return (
                              <button
                                key={`${cite.item_id ?? cite.item_name ?? idx}-${idx}`}
                                type="button"
                                className="digest-citation-pill"
                                disabled={!canInspect}
                                onClick={() => {
                                  if (cite.bin_id && cite.item_id) {
                                    setPreviewTarget({
                                      binId: cite.bin_id,
                                      itemId: cite.item_id,
                                    });
                                  }
                                }}
                              >
                                [{idx + 1}] {cite.item_name ?? "Document"}
                                {cite.version ? ` · v${cite.version}` : ""}
                                {cite.bin_title ? ` · ${cite.bin_title}` : ""}
                              </button>
                            );
                          })}
                        </div>
                      </div>
                    ) : null}
                  </div>
                ) : null}
              </article>
            );
          })}
          {runsQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">No digests generated yet.</p>
          ) : null}
        </div>
      </article>

      <article className="bin-workbench-card">
        <h3>Create digest schedule</h3>
        <p className="bin-panel-copy">
          Scheduled daily and weekly digests run automatically in the background, or you can
          trigger a digest immediately at any time.
        </p>

        {!canCreate ? (
          <p className="bin-panel-copy">
            Workspace viewers can read digests in the inbox but cannot create schedules.
          </p>
        ) : (
          <form className="bin-form" onSubmit={onCreate}>
            <label>
              Digest name
              <input
                required
                maxLength={160}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="Example: Daily Engineering Updates"
              />
            </label>
            <label>
              Target bin
              <select
                aria-label="Digest target bin"
                value={binId}
                onChange={(event) => setBinId(event.target.value)}
              >
                <option value="">All accessible bins</option>
                {bins.map((bin) => (
                  <option key={bin.id} value={bin.id}>
                    {bin.title}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Cadence
              <select
                aria-label="Digest cadence"
                value={cadence}
                onChange={(event) => setCadence(event.target.value as DigestCadence)}
              >
                <option value="daily">Daily</option>
                <option value="weekly">Weekly</option>
              </select>
            </label>
            <button
              type="submit"
              className="bins-primary-button"
              disabled={createMutation.isPending || !name.trim()}
            >
              {createMutation.isPending ? "Creating…" : "Create schedule"}
            </button>
          </form>
        )}
      </article>

      <ConfirmDialog
        open={confirmDelete !== null}
        title={`Delete ${confirmDelete?.name ?? "this schedule"}?`}
        description="This digest schedule and its run history will be removed."
        confirmLabel="Delete schedule"
        destructive
        pending={deleteMutation.isPending}
        onCancel={() => setConfirmDelete(null)}
        onConfirm={() => {
          if (!confirmDelete) return;
          setNotice("");
          deleteMutation.mutate(confirmDelete.id);
        }}
      />
      <SourcePreviewDrawer
        binId={previewTarget?.binId ?? null}
        itemId={previewTarget?.itemId ?? null}
        onClose={() => setPreviewTarget(null)}
      />
    </div>
  );
}
