import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState, type FormEvent } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { useBins } from "@/hooks/useBins";
import { apiFetch, getApiBaseUrl } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type { ApiKeyCreatedRecord, ApiKeyRecord, ApiKeyScope } from "@/types/apiKeys";

const SCOPE_OPTIONS: Array<{ value: ApiKeyScope; label: string; hint: string }> = [
  { value: "read", label: "Read", hint: "Search, ask, and read documents/resources" },
  { value: "write", label: "Write", hint: "Ingest notes and append document versions" },
  { value: "a2a:delegate", label: "A2A Delegate", hint: "List and delegate to registered A2A peers" },
];

function resolveMcpEndpointUrl(): string {
  const configured = getApiBaseUrl().trim().replace(/\/$/, "");
  if (configured) {
    return `${configured}/mcp`;
  }
  if (typeof window !== "undefined" && window.location?.origin) {
    return `${window.location.origin.replace(/\/$/, "")}/mcp`;
  }
  return "/mcp";
}

export function ApiKeysMcpPanel() {
  const client = useQueryClient();
  const { workspace } = useWorkspace();
  const workspaceKey = workspace?.id ?? "personal";
  const binsQuery = useBins();
  const accessibleBins = binsQuery.data ?? [];

  const keysQuery = useQuery({
    queryKey: ["api-keys", workspaceKey],
    queryFn: () => apiFetch<ApiKeyRecord[]>("/api/v1/api-keys"),
  });

  const [name, setName] = useState("");
  const [expiresInDays, setExpiresInDays] = useState<string>("90");
  const [selectedScopes, setSelectedScopes] = useState<ApiKeyScope[]>(["read"]);
  const [maxRequestsPerDay, setMaxRequestsPerDay] = useState<string>("");
  const [maxCostUsdPerDay, setMaxCostUsdPerDay] = useState<string>("");
  const [selectedBinIds, setSelectedBinIds] = useState<string[]>([]);
  const [revealedKey, setRevealedKey] = useState<{ id: string; secret: string } | null>(null);
  const [notice, setNotice] = useState("");
  const [confirmRevoke, setConfirmRevoke] = useState<ApiKeyRecord | null>(null);

  const createMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      apiFetch<ApiKeyCreatedRecord>("/api/v1/api-keys", { method: "POST", body }),
    onSuccess: (created) => {
      setName("");
      setSelectedScopes(["read"]);
      setMaxRequestsPerDay("");
      setMaxCostUsdPerDay("");
      setSelectedBinIds([]);
      setRevealedKey({ id: created.id, secret: created.api_key });
      setNotice("API key created. Copy it now before leaving this tab.");
      void client.invalidateQueries({ queryKey: ["api-keys", workspaceKey] });
    },
  });

  const revokeMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(`/api/v1/api-keys/${id}`, { method: "DELETE" }),
    onSuccess: (_data, revokedId) => {
      setRevealedKey((prev) => (prev?.id === revokedId ? null : prev));
      setNotice("API key revoked.");
      void client.invalidateQueries({ queryKey: ["api-keys", workspaceKey] });
    },
    onSettled: () => {
      setConfirmRevoke(null);
    },
  });

  useEffect(() => {
    setRevealedKey(null);
    setSelectedBinIds([]);
    setNotice("");
    setConfirmRevoke(null);
    createMutation.reset();
    revokeMutation.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceKey]);

  const clearErrors = () => {
    createMutation.reset();
    revokeMutation.reset();
  };

  const activeError = createMutation.error || revokeMutation.error || keysQuery.error;

  const mcpSnippet = useMemo(() => {
    const tokenValue = revealedKey?.secret ?? "YOUR_API_KEY";
    const headers: Record<string, string> = {
      Authorization: `Bearer ${tokenValue}`,
    };
    if (workspace?.id) {
      headers["X-Workspace-ID"] = workspace.id;
    }
    return JSON.stringify(
      {
        mcpServers: {
          "self-rag-atlas": {
            url: resolveMcpEndpointUrl(),
            headers,
          },
        },
      },
      null,
      2,
    );
  }, [revealedKey, workspace?.id]);

  const onCreate = (event: FormEvent) => {
    event.preventDefault();
    setNotice("");
    clearErrors();
    const trimmed = name.trim();
    if (!trimmed) {
      return;
    }
    const validSelectedBins = selectedBinIds.filter((id) =>
      accessibleBins.some((bin) => bin.id === id),
    );
    const scopesToSend: ApiKeyScope[] =
      selectedScopes.length > 0 ? selectedScopes : ["read"];
    const parsedMaxReq = maxRequestsPerDay.trim() ? Number(maxRequestsPerDay) : null;
    const parsedMaxCost = maxCostUsdPerDay.trim() ? Number(maxCostUsdPerDay) : null;
    createMutation.mutate({
      name: trimmed,
      scopes: scopesToSend,
      ...(validSelectedBins.length > 0 ? { allowed_bin_ids: validSelectedBins } : {}),
      ...(expiresInDays ? { expires_in_days: Number(expiresInDays) } : {}),
      ...(parsedMaxReq && Number.isFinite(parsedMaxReq) && parsedMaxReq > 0
        ? { max_requests_per_day: Math.floor(parsedMaxReq) }
        : {}),
      ...(parsedMaxCost && Number.isFinite(parsedMaxCost) && parsedMaxCost > 0
        ? { max_cost_usd_per_day: parsedMaxCost }
        : {}),
    });
  };

  const copyText = (value: string, successMessage: string) => {
    clearErrors();
    if (!navigator.clipboard?.writeText) {
      setNotice("Select and copy the text manually.");
      return;
    }
    void navigator.clipboard
      .writeText(value)
      .then(() => setNotice(successMessage))
      .catch(() => setNotice("Select and copy the text manually."));
  };

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <h3>API keys &amp; MCP server</h3>
        <p className="bin-panel-copy">
          Connect external clients such as Cursor or Claude Desktop to your knowledge bins over
          Streamable HTTP MCP or A2A. Keys default to read-only and enforce your bin permissions
          and daily budgets.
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

        {revealedKey ? (
          <div className="api-key-reveal">
            <label>
              Copy your new API key now (shown once)
              <input
                readOnly
                value={revealedKey.secret}
                onFocus={(event) => event.target.select()}
              />
            </label>
            <div className="connector-actions">
              <button
                type="button"
                className="bins-primary-button"
                onClick={() => copyText(revealedKey.secret, "API key copied.")}
              >
                Copy key
              </button>
              <button type="button" onClick={() => setRevealedKey(null)}>
                Dismiss
              </button>
            </div>
          </div>
        ) : null}

        <div className="mcp-config-block">
          <div className="connector-run-head">
            <strong>MCP client configuration</strong>
            <button
              type="button"
              onClick={() => copyText(mcpSnippet, "MCP configuration copied.")}
            >
              Copy config
            </button>
          </div>
          <p className="connector-meta">
            Read tools: <code>list_bins</code>, <code>search_bins</code>, <code>ask_bins</code>,{" "}
            <code>get_document</code> · Write tools: <code>ingest_text</code>,{" "}
            <code>append_document</code> · A2A bridge: <code>list_agents</code>,{" "}
            <code>delegate_to_agent</code>.
          </p>
          <pre className="mcp-config-snippet">
            <code>{mcpSnippet}</code>
          </pre>
        </div>

        <h4>Issued keys</h4>
        {keysQuery.isLoading ? <p>Loading API keys…</p> : null}
        <div className="connector-list">
          {keysQuery.data?.map((key) => {
            const isRevoked = Boolean(key.revoked_at);
            const isExpired =
              !isRevoked &&
              Boolean(key.expires_at) &&
              new Date(key.expires_at!).getTime() <= Date.now();
            const statusLabel = isRevoked ? "Revoked" : isExpired ? "Expired" : "Active";
            const scopeLabel = key.allowed_bin_ids?.length
              ? `${key.allowed_bin_ids.length} selected bin${key.allowed_bin_ids.length === 1 ? "" : "s"}`
              : "All accessible bins";
            return (
              <article key={key.id} className="connector-card">
                <div className="connector-run-head">
                  <strong>{key.name}</strong>
                  <span className="connector-meta">{statusLabel}</span>
                </div>
                <p className="connector-meta">
                  Prefix: <code>{key.key_prefix}…</code> · Scope: {key.scopes.join(", ")} ·{" "}
                  {scopeLabel}
                </p>
                <p className="connector-meta">
                  {key.last_used_at
                    ? `Last used: ${new Date(key.last_used_at).toLocaleString()}`
                    : "Never used"}
                  {key.expires_at
                    ? ` · Expires ${new Date(key.expires_at).toLocaleDateString()}`
                    : " · No expiration"}
                </p>
                {key.max_requests_per_day != null ||
                key.max_cost_usd_per_day != null ||
                (key.requests_today ?? 0) > 0 ||
                (key.cost_usd_today ?? 0) > 0 ? (
                  <p className="connector-meta">
                    Today: {key.requests_today ?? 0}
                    {key.max_requests_per_day != null ? ` / ${key.max_requests_per_day}` : ""}{" "}
                    reqs · ${(key.cost_usd_today ?? 0).toFixed(4)}
                    {key.max_cost_usd_per_day != null
                      ? ` / $${key.max_cost_usd_per_day.toFixed(2)}`
                      : ""}
                  </p>
                ) : null}
                {!isRevoked ? (
                  <div className="connector-actions">
                    <button
                      type="button"
                      className="company-danger"
                      aria-label={`Revoke ${key.name}`}
                      disabled={revokeMutation.isPending}
                      onClick={() => {
                        setNotice("");
                        clearErrors();
                        setConfirmRevoke(key);
                      }}
                    >
                      Revoke
                    </button>
                  </div>
                ) : null}
              </article>
            );
          })}
          {keysQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">
              No API keys issued yet. Generate a read-only key on the right to connect an MCP
              client.
            </p>
          ) : null}
        </div>
      </article>

      <article className="bin-workbench-card">
        <h3>Generate scoped API key</h3>
        <p className="bin-panel-copy">
          Keys are hashed with SHA-256 before storage. Restrict scopes, bins, and optional daily
          request or USD budgets to prevent runaway agent loops.
        </p>

        <form className="bin-form" onSubmit={onCreate}>
          <label>
            Key name
            <input
              required
              maxLength={120}
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="Example: Cursor IDE"
            />
          </label>

          <fieldset className="company-checklist">
            <legend>Scopes</legend>
            {SCOPE_OPTIONS.map((opt) => (
              <label key={opt.value} title={opt.hint}>
                <input
                  type="checkbox"
                  checked={selectedScopes.includes(opt.value)}
                  onChange={(event) =>
                    setSelectedScopes((prev) =>
                      event.target.checked
                        ? [...prev, opt.value]
                        : prev.filter((item) => item !== opt.value),
                    )
                  }
                />
                {opt.label} — {opt.hint}
              </label>
            ))}
          </fieldset>

          <label>
            Daily request cap (optional)
            <input
              type="number"
              min={1}
              max={1000000}
              step={1}
              value={maxRequestsPerDay}
              onChange={(event) => setMaxRequestsPerDay(event.target.value)}
              placeholder="Unlimited"
            />
          </label>

          <label>
            Daily USD budget cap (optional)
            <input
              type="number"
              min={0.01}
              max={100000}
              step={0.01}
              value={maxCostUsdPerDay}
              onChange={(event) => setMaxCostUsdPerDay(event.target.value)}
              placeholder="Unlimited"
            />
          </label>

          <label>
            Expiration
            <select
              aria-label="Key expiration"
              value={expiresInDays}
              onChange={(event) => setExpiresInDays(event.target.value)}
            >
              <option value="30">30 days</option>
              <option value="90">90 days</option>
              <option value="365">1 year</option>
              <option value="">No expiration</option>
            </select>
          </label>

          {accessibleBins.length > 0 ? (
            <fieldset className="company-checklist">
              <legend>Limit to specific bins (optional)</legend>
              {accessibleBins.map((bin) => (
                <label key={bin.id}>
                  <input
                    type="checkbox"
                    checked={selectedBinIds.includes(bin.id)}
                    onChange={(event) =>
                      setSelectedBinIds((prev) =>
                        event.target.checked
                          ? [...prev, bin.id]
                          : prev.filter((id) => id !== bin.id),
                      )
                    }
                  />
                  {bin.title}
                </label>
              ))}
            </fieldset>
          ) : null}

          <button
            type="submit"
            className="bins-primary-button"
            disabled={createMutation.isPending || !name.trim() || selectedScopes.length === 0}
          >
            {createMutation.isPending ? "Generating…" : "Generate key"}
          </button>
        </form>
      </article>

      <ConfirmDialog
        open={confirmRevoke !== null}
        title={`Revoke ${confirmRevoke?.name ?? "this API key"}?`}
        description="Any MCP client or external integration using this key will immediately lose access."
        confirmLabel="Revoke key"
        destructive
        pending={revokeMutation.isPending}
        onCancel={() => setConfirmRevoke(null)}
        onConfirm={() => {
          if (!confirmRevoke) return;
          setNotice("");
          revokeMutation.mutate(confirmRevoke.id);
        }}
      />
    </div>
  );
}
