import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { useBins } from "@/hooks/useBins";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type {
  ConnectorProvider,
  ConnectorRecord,
  ConnectorSchedule,
  OAuthProvidersStatus,
  SyncRunRecord,
} from "@/types/connectors";

const PROVIDER_LABELS: Record<ConnectorProvider, string> = {
  web: "Web crawler",
  notion: "Notion",
  gdrive: "Google Drive",
  github: "GitHub repository",
  local_folder: "Local folder",
};

const SCHEDULE_LABELS: Record<ConnectorSchedule, string> = {
  manual: "Manual only",
  hourly: "Hourly",
  daily: "Daily",
};

function ConnectorRunHistory({ connectorId }: { connectorId: string }) {
  const runsQuery = useQuery({
    queryKey: ["connector-runs", connectorId],
    queryFn: () => apiFetch<SyncRunRecord[]>(`/api/v1/connectors/${connectorId}/runs`),
    refetchInterval: (query) => {
      const runs = query.state.data;
      const hasActive = runs?.some((r) => r.status === "queued" || r.status === "running");
      return hasActive ? 3000 : false;
    },
  });

  if (runsQuery.isLoading) {
    return <p className="connector-runs-empty">Loading sync history…</p>;
  }
  if (runsQuery.error) {
    return (
      <p className="bins-inline-error" role="alert">
        {runsQuery.error.message}
      </p>
    );
  }
  if (!runsQuery.data?.length) {
    return <p className="connector-runs-empty">No sync runs recorded yet.</p>;
  }

  return (
    <ul className="connector-runs-list">
      {runsQuery.data.map((run) => (
        <li key={run.id} className="connector-run-row">
          <div className="connector-run-head">
            <strong>
              {run.status} ({run.trigger})
            </strong>
            <span>
              {run.completed_at
                ? new Date(run.completed_at).toLocaleString()
                : run.created_at
                  ? new Date(run.created_at).toLocaleString()
                  : "Pending"}
            </span>
          </div>
          <p className="connector-run-counts">
            +{run.items_added} added · ~{run.items_updated} updated · -{run.items_deleted} removed ·{" "}
            {run.items_skipped} unchanged
          </p>
          {run.error_message ? (
            <p className="bins-inline-error">{run.error_message}</p>
          ) : null}
        </li>
      ))}
    </ul>
  );
}

export function ConnectorSourcesPanel() {
  const client = useQueryClient();
  const { workspace } = useWorkspace();
  const workspaceKey = workspace?.id ?? "personal";
  const binsQuery = useBins();
  const editableBins = (binsQuery.data ?? []).filter((bin) => bin.can_edit !== false);

  const connectorsQuery = useQuery({
    queryKey: ["connectors", workspaceKey],
    queryFn: () => apiFetch<ConnectorRecord[]>("/api/v1/connectors"),
    refetchInterval: (query) => {
      const list = query.state.data;
      const hasActive = list?.some(
        (c) => c.last_sync_status === "queued" || c.last_sync_status === "running",
      );
      return hasActive ? 3000 : false;
    },
  });

  const [provider, setProvider] = useState<ConnectorProvider>("web");
  const [name, setName] = useState("");
  const [binId, setBinId] = useState("");
  const [schedule, setSchedule] = useState<ConnectorSchedule>("manual");

  // Web crawler fields
  const [webUrl, setWebUrl] = useState("");
  const [webMode, setWebMode] = useState<"crawl" | "single" | "sitemap">("crawl");
  const [webMaxPages, setWebMaxPages] = useState("15");
  const [webPathPrefix, setWebPathPrefix] = useState("");

  // Notion fields
  const [notionToken, setNotionToken] = useState("");
  const [notionQuery, setNotionQuery] = useState("");

  const oauthProvidersQuery = useQuery({
    queryKey: ["connector-oauth-providers"],
    queryFn: async () => {
      try {
        const res = await apiFetch<OAuthProvidersStatus>("/api/v1/connectors/oauth/providers");
        return { google: Boolean(res?.google), notion: Boolean(res?.notion) };
      } catch {
        return { google: false, notion: false };
      }
    },
    staleTime: 60_000,
  });

  // Google Drive fields
  const [gdriveToken, setGdriveToken] = useState("");
  const [gdriveRefreshToken, setGdriveRefreshToken] = useState("");
  const [gdriveFolderId, setGdriveFolderId] = useState("");

  // GitHub fields
  const [githubRepo, setGithubRepo] = useState("");
  const [githubBranch, setGithubBranch] = useState("");
  const [githubPathPrefix, setGithubPathPrefix] = useState("");
  const [githubToken, setGithubToken] = useState("");

  // Local folder fields
  const [localFolderPath, setLocalFolderPath] = useState("");

  const [expandedRunsId, setExpandedRunsId] = useState<string | null>(null);
  const [notice, setNotice] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<ConnectorRecord | null>(null);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const params = new URLSearchParams(window.location.search);
    const oauthState = params.get("oauth");
    if (oauthState === "connected") {
      const oauthProv = params.get("provider") || "OAuth";
      setNotice(`Connected ${oauthProv} via OAuth2. Trigger a sync whenever you are ready.`);
      void client.invalidateQueries({ queryKey: ["connectors", workspaceKey] });
    } else if (oauthState === "error") {
      const reason = params.get("reason") || "authorization cancelled";
      setNotice(`OAuth2 connection did not complete: ${reason}`);
    }
  }, [client, workspaceKey]);

  const oauthStartMutation = useMutation({
    mutationFn: ({ oauthProvider, body }: { oauthProvider: "google" | "notion"; body: Record<string, unknown> }) =>
      apiFetch<{ authorization_url: string; state: string }>(
        `/api/v1/connectors/oauth/${oauthProvider}/authorize`,
        { method: "POST", body },
      ),
    onSuccess: (data) => {
      if (data.authorization_url && typeof window !== "undefined") {
        window.location.assign(data.authorization_url);
      }
    },
  });

  const selectedBinId = editableBins.some((bin) => bin.id === binId)
    ? binId
    : (editableBins[0]?.id ?? "");

  const createMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      apiFetch<ConnectorRecord>("/api/v1/connectors", { method: "POST", body }),
    onSuccess: () => {
      setName("");
      setWebUrl("");
      setWebPathPrefix("");
      setNotionToken("");
      setNotionQuery("");
      setGdriveToken("");
      setGdriveRefreshToken("");
      setGdriveFolderId("");
      setGithubRepo("");
      setGithubBranch("");
      setGithubPathPrefix("");
      setGithubToken("");
      setLocalFolderPath("");
      setNotice("Source connected. Trigger a sync whenever you are ready.");
      void client.invalidateQueries({ queryKey: ["connectors", workspaceKey] });
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Record<string, unknown> }) =>
      apiFetch<ConnectorRecord>(`/api/v1/connectors/${id}`, { method: "PATCH", body }),
    onSuccess: () => {
      setNotice("Source updated.");
      void client.invalidateQueries({ queryKey: ["connectors", workspaceKey] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(`/api/v1/connectors/${id}`, { method: "DELETE" }),
    onSuccess: () => {
      setNotice("Source removed.");
      void client.invalidateQueries({ queryKey: ["connectors", workspaceKey] });
    },
    onSettled: () => {
      setConfirmDelete(null);
    },
  });

  const syncMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<SyncRunRecord>(`/api/v1/connectors/${id}/sync`, { method: "POST" }),
    onSuccess: (_run, id) => {
      setNotice("Sync queued.");
      void client.invalidateQueries({ queryKey: ["connectors", workspaceKey] });
      void client.invalidateQueries({ queryKey: ["connector-runs", id] });
    },
  });

  const clearErrors = () => {
    createMutation.reset();
    updateMutation.reset();
    deleteMutation.reset();
    syncMutation.reset();
  };

  const activeError =
    createMutation.error ||
    updateMutation.error ||
    deleteMutation.error ||
    syncMutation.error ||
    oauthStartMutation.error ||
    connectorsQuery.error;

  const isCreateValid =
    Boolean(name.trim()) &&
    Boolean(selectedBinId) &&
    (provider === "web"
      ? Boolean(webUrl.trim())
      : provider === "notion"
        ? Boolean(notionToken.trim())
        : provider === "gdrive"
          ? Boolean(gdriveToken.trim() || gdriveRefreshToken.trim())
          : provider === "github"
            ? Boolean(githubRepo.trim())
            : Boolean(localFolderPath.trim()));

  const onCreate = (event: FormEvent) => {
    event.preventDefault();
    setNotice("");
    clearErrors();
    if (!isCreateValid) {
      return;
    }

    let config: Record<string, unknown> = {};
    let credentials: Record<string, unknown> | undefined;

    if (provider === "web") {
      config = {
        url: webUrl.trim(),
        mode: webMode,
        max_pages: Number(webMaxPages) || 15,
        ...(webPathPrefix.trim() ? { path_prefix: webPathPrefix.trim() } : {}),
      };
    } else if (provider === "notion") {
      config = {
        ...(notionQuery.trim() ? { query: notionQuery.trim() } : {}),
      };
      credentials = { token: notionToken.trim() };
    } else if (provider === "gdrive") {
      config = {
        ...(gdriveFolderId.trim() ? { folder_id: gdriveFolderId.trim() } : {}),
      };
      credentials = {
        ...(gdriveToken.trim() ? { access_token: gdriveToken.trim() } : {}),
        ...(gdriveRefreshToken.trim()
          ? { refresh_token: gdriveRefreshToken.trim() }
          : {}),
      };
    } else if (provider === "github") {
      config = {
        repo: githubRepo.trim(),
        ...(githubBranch.trim() ? { branch: githubBranch.trim() } : {}),
        ...(githubPathPrefix.trim() ? { path_prefix: githubPathPrefix.trim() } : {}),
      };
      if (githubToken.trim()) {
        credentials = { token: githubToken.trim() };
      }
    } else {
      config = {
        path: localFolderPath.trim(),
        recursive: true,
      };
    }

    createMutation.mutate({
      bin_id: selectedBinId,
      provider,
      name: name.trim(),
      config,
      credentials,
      sync_schedule: schedule,
      enabled: true,
    });
  };

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <h3>Connected sources</h3>
        <p className="bin-panel-copy">
          Sync external documentation sites, Notion workspaces, or Google Drive folders into
          selected bins with automatic incremental updates and deletion cleanup.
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

        {connectorsQuery.isLoading ? <p>Loading sources…</p> : null}

        <div className="connector-list">
          {connectorsQuery.data?.map((connector) => {
            const isExpanded = expandedRunsId === connector.id;
            const urlPreview =
              connector.provider === "web" && typeof connector.config.url === "string"
                ? connector.config.url
                : null;
            return (
              <section key={connector.id} className="connector-card">
                <div className="connector-card-head">
                  <div>
                    <strong>{connector.name}</strong>
                    <p className="connector-meta">
                      {PROVIDER_LABELS[connector.provider]} · Bin:{" "}
                      {connector.bin_title ?? connector.bin_id.slice(0, 8)} ·{" "}
                      {connector.enabled ? SCHEDULE_LABELS[connector.sync_schedule] : "Paused"}
                    </p>
                    {urlPreview ? (
                      <p className="connector-meta">{urlPreview}</p>
                    ) : null}
                    {connector.key_hint ? (
                      <p className="connector-meta">Credential stored ({connector.key_hint})</p>
                    ) : null}
                    <p className="connector-meta">
                      {connector.last_synced_at
                        ? `Last sync: ${new Date(connector.last_synced_at).toLocaleString()} (${connector.last_sync_status ?? "completed"})`
                        : connector.last_sync_status
                          ? `Status: ${connector.last_sync_status}`
                          : "Not synced yet"}
                    </p>
                    {connector.last_error ? (
                      <p className="bins-inline-error">{connector.last_error}</p>
                    ) : null}
                  </div>
                </div>

                <div className="connector-actions">
                  {connector.can_edit ? (
                    <>
                      <button
                        type="button"
                        className="bins-primary-button"
                        disabled={syncMutation.isPending}
                        onClick={() => {
                          setNotice("");
                          clearErrors();
                          syncMutation.mutate(connector.id);
                        }}
                      >
                        Sync now
                      </button>
                      <label className="sr-only" htmlFor={`schedule-${connector.id}`}>
                        Schedule for {connector.name}
                      </label>
                      <select
                        id={`schedule-${connector.id}`}
                        value={connector.sync_schedule}
                        disabled={updateMutation.isPending}
                        onChange={(event) =>
                          updateMutation.mutate({
                            id: connector.id,
                            body: { sync_schedule: event.target.value },
                          })
                        }
                      >
                        <option value="manual">Manual only</option>
                        <option value="hourly">Hourly</option>
                        <option value="daily">Daily</option>
                      </select>
                      <button
                        type="button"
                        disabled={updateMutation.isPending}
                        onClick={() =>
                          updateMutation.mutate({
                            id: connector.id,
                            body: { enabled: !connector.enabled },
                          })
                        }
                      >
                        {connector.enabled ? "Pause" : "Resume"}
                      </button>
                    </>
                  ) : null}

                  <button
                    type="button"
                    aria-expanded={isExpanded}
                    onClick={() =>
                      setExpandedRunsId(isExpanded ? null : connector.id)
                    }
                  >
                    {isExpanded ? "Hide history" : "History"}
                  </button>

                  {connector.can_edit ? (
                    <button
                      type="button"
                      className="company-danger"
                      disabled={deleteMutation.isPending}
                      onClick={() => setConfirmDelete(connector)}
                    >
                      Delete
                    </button>
                  ) : null}
                </div>

                {isExpanded ? <ConnectorRunHistory connectorId={connector.id} /> : null}
              </section>
            );
          })}
          {connectorsQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">
              No external sources connected yet. Add a Web crawler, Notion, or Google Drive source
              to keep a bin automatically up to date.
            </p>
          ) : null}
        </div>
      </article>

      <article className="bin-workbench-card">
        <h3>Add a source</h3>
        <p className="bin-panel-copy">
          Credentials are encrypted at rest before saving and never returned by the API.
        </p>

        {editableBins.length === 0 ? (
          <p className="bin-panel-copy">
            Create or select an editable bin first before attaching an automated source.
          </p>
        ) : (
          <form className="bin-form" onSubmit={onCreate}>
            <label>
              Provider
              <select
                aria-label="Source provider"
                value={provider}
                onChange={(event) => {
                  clearErrors();
                  setProvider(event.target.value as ConnectorProvider);
                }}
              >
                <option value="web">Web crawler (URL or sitemap)</option>
                <option value="github">GitHub repository</option>
                <option value="local_folder">Local folder (allowlisted server path)</option>
                <option value="notion">Notion</option>
                <option value="gdrive">Google Drive</option>
              </select>
            </label>

            <label>
              Source name
              <input
                required
                maxLength={255}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder={
                  provider === "web"
                    ? "Example: FastAPI Docs"
                    : provider === "github"
                      ? "Example: Atlas Docs Repo"
                      : provider === "local_folder"
                        ? "Example: Engineering Runbooks"
                        : provider === "notion"
                          ? "Example: Engineering Wiki"
                          : "Example: Architecture RFCs"
                }
              />
            </label>

            <label>
              Target bin
              <select
                aria-label="Target bin"
                value={selectedBinId}
                onChange={(event) => setBinId(event.target.value)}
                required
              >
                {editableBins.map((bin) => (
                  <option key={bin.id} value={bin.id}>
                    {bin.title}
                  </option>
                ))}
              </select>
            </label>

            <label>
              Sync schedule
              <select
                aria-label="Sync schedule"
                value={schedule}
                onChange={(event) => setSchedule(event.target.value as ConnectorSchedule)}
              >
                <option value="manual">Manual only</option>
                <option value="hourly">Hourly</option>
                <option value="daily">Daily</option>
              </select>
            </label>

            {provider === "web" ? (
              <>
                <label>
                  Start URL or sitemap XML
                  <input
                    type="url"
                    required
                    value={webUrl}
                    onChange={(event) => setWebUrl(event.target.value)}
                    placeholder="https://docs.example.com/guide"
                  />
                </label>
                <label>
                  Crawl mode
                  <select
                    value={webMode}
                    onChange={(event) =>
                      setWebMode(event.target.value as "crawl" | "single" | "sitemap")
                    }
                  >
                    <option value="crawl">Crawl same-site links</option>
                    <option value="single">Single page only</option>
                    <option value="sitemap">XML sitemap</option>
                  </select>
                </label>
                <label>
                  Max pages
                  <input
                    type="number"
                    min={1}
                    max={25}
                    value={webMaxPages}
                    onChange={(event) => setWebMaxPages(event.target.value)}
                  />
                </label>
                <label>
                  Path prefix (optional)
                  <input
                    value={webPathPrefix}
                    onChange={(event) => setWebPathPrefix(event.target.value)}
                    placeholder="/docs"
                  />
                </label>
              </>
            ) : null}

            {provider === "notion" ? (
              <>
                {oauthProvidersQuery.data?.notion ? (
                  <div className="oauth-connect-box">
                    <button
                      type="button"
                      className="bins-secondary-button"
                      disabled={!selectedBinId || oauthStartMutation.isPending}
                      onClick={() =>
                        oauthStartMutation.mutate({
                          oauthProvider: "notion",
                          body: {
                            bin_id: selectedBinId,
                            name: name.trim() || "Notion Workspace",
                            config: notionQuery.trim() ? { query: notionQuery.trim() } : {},
                            sync_schedule: schedule,
                          },
                        })
                      }
                    >
                      {oauthStartMutation.isPending
                        ? "Redirecting…"
                        : "Connect with Notion (OAuth2)"}
                    </button>
                    <span className="bin-panel-copy">or enter an integration token manually below</span>
                  </div>
                ) : null}
                <label>
                  Notion integration token
                  <input
                    type="password"
                    autoComplete="new-password"
                    required
                    value={notionToken}
                    onChange={(event) => setNotionToken(event.target.value)}
                    placeholder="ntn_..."
                  />
                </label>
                <label>
                  Page search filter (optional)
                  <input
                    value={notionQuery}
                    onChange={(event) => setNotionQuery(event.target.value)}
                    placeholder="Runbook"
                  />
                </label>
              </>
            ) : null}

            {provider === "gdrive" ? (
              <>
                {oauthProvidersQuery.data?.google ? (
                  <div className="oauth-connect-box">
                    <button
                      type="button"
                      className="bins-secondary-button"
                      disabled={!selectedBinId || oauthStartMutation.isPending}
                      onClick={() =>
                        oauthStartMutation.mutate({
                          oauthProvider: "google",
                          body: {
                            bin_id: selectedBinId,
                            name: name.trim() || "Google Drive",
                            config: gdriveFolderId.trim() ? { folder_id: gdriveFolderId.trim() } : {},
                            sync_schedule: schedule,
                          },
                        })
                      }
                    >
                      {oauthStartMutation.isPending
                        ? "Redirecting…"
                        : "Connect with Google Drive (OAuth2)"}
                    </button>
                    <span className="bin-panel-copy">or enter tokens manually below</span>
                  </div>
                ) : null}
                <label>
                  Google Drive access token
                  <input
                    type="password"
                    autoComplete="new-password"
                    required={!gdriveRefreshToken.trim()}
                    value={gdriveToken}
                    onChange={(event) => setGdriveToken(event.target.value)}
                    placeholder="ya29...."
                  />
                </label>
                <label>
                  Refresh token (optional)
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={gdriveRefreshToken}
                    onChange={(event) => setGdriveRefreshToken(event.target.value)}
                    placeholder="1//0..."
                  />
                </label>
                <label>
                  Folder ID (optional)
                  <input
                    value={gdriveFolderId}
                    onChange={(event) => setGdriveFolderId(event.target.value)}
                    placeholder="1A2B3C..."
                  />
                </label>
              </>
            ) : null}

            {provider === "github" ? (
              <>
                <label>
                  Repository (owner/repo)
                  <input
                    required
                    value={githubRepo}
                    onChange={(event) => setGithubRepo(event.target.value)}
                    placeholder="fastapi/fastapi"
                  />
                </label>
                <label>
                  Branch (optional — defaults to repository default branch)
                  <input
                    value={githubBranch}
                    onChange={(event) => setGithubBranch(event.target.value)}
                    placeholder="main"
                  />
                </label>
                <label>
                  Path prefix (optional)
                  <input
                    value={githubPathPrefix}
                    onChange={(event) => setGithubPathPrefix(event.target.value)}
                    placeholder="docs"
                  />
                </label>
                <label>
                  Personal Access Token (optional for public repos)
                  <input
                    type="password"
                    autoComplete="new-password"
                    value={githubToken}
                    onChange={(event) => setGithubToken(event.target.value)}
                    placeholder="ghp_..."
                  />
                </label>
              </>
            ) : null}

            {provider === "local_folder" ? (
              <label>
                Allowlisted server folder path
                <input
                  required
                  value={localFolderPath}
                  onChange={(event) => setLocalFolderPath(event.target.value)}
                  placeholder="/data/synced-docs"
                />
              </label>
            ) : null}

            <button
              type="submit"
              className="bins-primary-button"
              disabled={createMutation.isPending || !isCreateValid}
            >
              {createMutation.isPending ? "Saving…" : "Add source"}
            </button>
          </form>
        )}
      </article>

      <ConfirmDialog
        open={confirmDelete !== null}
        title={`Delete ${confirmDelete?.name ?? "this source"}?`}
        description="Scheduled syncs and stored credentials for this source will be removed immediately. Already-ingested documents stay in the bin unless you delete them."
        confirmLabel="Delete source"
        destructive
        pending={deleteMutation.isPending}
        onCancel={() => setConfirmDelete(null)}
        onConfirm={() => {
          if (!confirmDelete) return;
          const targetId = confirmDelete.id;
          setConfirmDelete(null);
          deleteMutation.mutate(targetId);
        }}
      />
    </div>
  );
}
