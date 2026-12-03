import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { ConfirmDialog } from "@/components/ConfirmDialog";
import { CopyTextButton, MessageContent } from "@/components/MessageContent";
import { API_BASE_URL, apiFetch } from "@/lib/api/client";
import { useWorkspace } from "@/lib/workspace/context";
import type { A2ADelegateResponse, A2APeerRecord } from "@/types/a2a";

function resolveApiBase(): string {
  return API_BASE_URL.trim().replace(/\/$/, "");
}

export function A2APeersPanel() {
  const client = useQueryClient();
  const { workspace } = useWorkspace();
  const workspaceKey = workspace?.id ?? "personal";
  const canManagePeers = !workspace || workspace.role !== "viewer";

  const peersQuery = useQuery({
    queryKey: ["a2a-peers", workspaceKey],
    queryFn: () => apiFetch<A2APeerRecord[]>("/api/v1/a2a/peers"),
  });

  const [agentCardUrl, setAgentCardUrl] = useState("");
  const [name, setName] = useState("");
  const [authHeader, setAuthHeader] = useState("");
  const [requireApproval, setRequireApproval] = useState(true);
  const [notice, setNotice] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<A2APeerRecord | null>(null);

  const [delegatePeerId, setDelegatePeerId] = useState<string | null>(null);
  const [delegateMessage, setDelegateMessage] = useState("");
  const [delegateApproved, setDelegateApproved] = useState(false);
  const [delegateOutput, setDelegateOutput] = useState<A2ADelegateResponse | null>(null);

  const createMutation = useMutation({
    mutationFn: (body: Record<string, unknown>) =>
      apiFetch<A2APeerRecord>("/api/v1/a2a/peers", { method: "POST", body }),
    onSuccess: () => {
      setAgentCardUrl("");
      setName("");
      setAuthHeader("");
      setRequireApproval(true);
      setNotice("External A2A peer registered.");
      void client.invalidateQueries({ queryKey: ["a2a-peers", workspaceKey] });
    },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, body }: { id: string; body: Record<string, unknown> }) =>
      apiFetch<A2APeerRecord>(`/api/v1/a2a/peers/${id}`, { method: "PATCH", body }),
    onSuccess: () => {
      setNotice("Peer settings updated.");
      void client.invalidateQueries({ queryKey: ["a2a-peers", workspaceKey] });
    },
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) =>
      apiFetch<void>(`/api/v1/a2a/peers/${id}`, { method: "DELETE" }),
    onSuccess: (_data, deletedId) => {
      if (delegatePeerId === deletedId) {
        setDelegatePeerId(null);
        setDelegateOutput(null);
      }
      setNotice("A2A peer removed.");
      void client.invalidateQueries({ queryKey: ["a2a-peers", workspaceKey] });
    },
    onSettled: () => {
      setConfirmDelete(null);
    },
  });

  const delegateMutation = useMutation({
    mutationFn: ({ id, message, approved }: { id: string; message: string; approved: boolean }) =>
      apiFetch<A2ADelegateResponse>(`/api/v1/a2a/peers/${id}/delegate`, {
        method: "POST",
        body: { message, approved },
      }),
    onSuccess: (response) => {
      setDelegateOutput(response);
      setDelegateApproved(false);
      setNotice(`Received response from ${response.peer_name}.`);
    },
  });

  useEffect(() => {
    setAgentCardUrl("");
    setName("");
    setAuthHeader("");
    setRequireApproval(true);
    setNotice("");
    setConfirmDelete(null);
    setDelegatePeerId(null);
    setDelegateOutput(null);
    setDelegateMessage("");
    setDelegateApproved(false);
    createMutation.reset();
    updateMutation.reset();
    deleteMutation.reset();
    delegateMutation.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspaceKey]);

  const clearErrors = () => {
    createMutation.reset();
    updateMutation.reset();
    deleteMutation.reset();
    delegateMutation.reset();
  };

  const activeError =
    createMutation.error ||
    updateMutation.error ||
    deleteMutation.error ||
    delegateMutation.error ||
    peersQuery.error;

  const apiBase = resolveApiBase();
  const selfCardUrl = `${apiBase}/.well-known/agent.json`;

  const copyText = (value: string, successMessage: string) => {
    clearErrors();
    if (!navigator.clipboard?.writeText) {
      setNotice("Select and copy the URL manually.");
      return;
    }
    void navigator.clipboard
      .writeText(value)
      .then(() => setNotice(successMessage))
      .catch(() => setNotice("Select and copy the URL manually."));
  };

  const onRegister = (event: FormEvent) => {
    event.preventDefault();
    setNotice("");
    clearErrors();
    const trimmedUrl = agentCardUrl.trim();
    if (!trimmedUrl) {
      return;
    }
    createMutation.mutate({
      agent_card_url: trimmedUrl,
      ...(name.trim() ? { name: name.trim() } : {}),
      ...(authHeader.trim() ? { auth_header: authHeader.trim() } : {}),
      require_approval: requireApproval,
      enabled: true,
      discover: true,
    });
  };

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <h3>Agent-to-Agent (A2A) network</h3>
        <p className="bin-panel-copy">
          Publish this workspace as an A2A-compliant knowledge agent and delegate specialized tasks
          to trusted external A2A peers.
        </p>

        <div className="mcp-config-block">
          <div className="connector-run-head">
            <strong>This agent&apos;s public Agent Card</strong>
            <button
              type="button"
              onClick={() => copyText(selfCardUrl, "Agent Card URL copied.")}
            >
              Copy URL
            </button>
          </div>
          <p className="connector-meta">
            <code>{selfCardUrl}</code> · JSON-RPC endpoint: <code>{apiBase}/a2a</code>
          </p>
        </div>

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

        <h4>External A2A peers</h4>
        {peersQuery.isLoading ? <p>Loading A2A peers…</p> : null}
        <div className="connector-list">
          {peersQuery.data?.map((peer) => {
            const isDelegating = delegatePeerId === peer.id;
            return (
              <article key={peer.id} className="connector-card">
                <div className="connector-run-head">
                  <strong>{peer.name}</strong>
                  <span className="connector-meta">
                    {peer.enabled ? "Enabled" : "Paused"} ·{" "}
                    {peer.require_approval ? "Approval required" : "Auto-delegate"}
                  </span>
                </div>
                <p className="connector-meta">{peer.agent_card_url}</p>
                {peer.skills.length > 0 ? (
                  <p className="connector-meta">
                    Skills: {peer.skills.map((s) => s.name || s.id).filter(Boolean).join(", ")}
                  </p>
                ) : null}
                {peer.key_hint ? (
                  <p className="connector-meta">Auth header stored ({peer.key_hint})</p>
                ) : null}

                <div className="connector-actions">
                  <button
                    type="button"
                    className="bins-primary-button"
                    disabled={!peer.enabled}
                    aria-expanded={isDelegating}
                    onClick={() => {
                      clearErrors();
                      setDelegateMessage("");
                      setDelegateOutput(null);
                      setDelegateApproved(false);
                      setDelegatePeerId(isDelegating ? null : peer.id);
                    }}
                  >
                    {isDelegating ? "Close delegation" : "Delegate task"}
                  </button>
                  {canManagePeers && peer.can_manage !== false ? (
                    <>
                      <button
                        type="button"
                        disabled={updateMutation.isPending}
                        onClick={() => {
                          setNotice("");
                          clearErrors();
                          if (peer.enabled && delegatePeerId === peer.id) {
                            setDelegatePeerId(null);
                            setDelegateMessage("");
                          }
                          updateMutation.mutate({
                            id: peer.id,
                            body: { enabled: !peer.enabled },
                          });
                        }}
                      >
                        {peer.enabled ? "Pause" : "Resume"}
                      </button>
                      <button
                        type="button"
                        className="company-danger"
                        aria-label={`Delete ${peer.name}`}
                        disabled={deleteMutation.isPending}
                        onClick={() => {
                          setNotice("");
                          clearErrors();
                          setConfirmDelete(peer);
                        }}
                      >
                        Delete
                      </button>
                    </>
                  ) : null}
                </div>

                {isDelegating && peer.enabled ? (
                  <form
                    className="bin-form"
                    onSubmit={(event) => {
                      event.preventDefault();
                      setNotice("");
                      clearErrors();
                      if (!delegateMessage.trim()) return;
                      delegateMutation.mutate({
                        id: peer.id,
                        message: delegateMessage.trim(),
                        approved: delegateApproved,
                      });
                    }}
                  >
                    <label>
                      Prompt to send to {peer.name}
                      <textarea
                        rows={3}
                        required
                        maxLength={8000}
                        value={delegateMessage}
                        onChange={(event) => setDelegateMessage(event.target.value)}
                        placeholder="Ask the external agent to research or analyze a topic..."
                      />
                    </label>
                    {peer.require_approval ? (
                      <label className="a2a-approval-check">
                        <input
                          type="checkbox"
                          checked={delegateApproved}
                          onChange={(event) => setDelegateApproved(event.target.checked)}
                        />
                        I approve sending this prompt to external agent {peer.name}
                      </label>
                    ) : null}
                    <button
                      type="submit"
                      className="bins-primary-button"
                      disabled={
                        delegateMutation.isPending ||
                        !delegateMessage.trim() ||
                        (peer.require_approval && !delegateApproved)
                      }
                    >
                      {delegateMutation.isPending ? "Sending…" : "Send A2A task"}
                    </button>
                    {delegateOutput && delegateOutput.peer_id === peer.id ? (
                      <div className="digest-markdown-body">
                        <div className="connector-run-head" style={{ marginBottom: "0.4rem" }}>
                          <strong>
                            {delegateOutput.peer_name} ({delegateOutput.state})
                          </strong>
                          {delegateOutput.text ? (
                            <CopyTextButton text={delegateOutput.text} label="Copy response" />
                          ) : null}
                        </div>
                        <MessageContent
                          content={delegateOutput.text || "Completed with no text artifact."}
                        />
                      </div>
                    ) : null}
                  </form>
                ) : null}
              </article>
            );
          })}
          {peersQuery.data?.length === 0 ? (
            <p className="bin-panel-copy">
              No external A2A peers registered yet. Try connecting the built-in companion agent at{" "}
              <code>http://companion-agent:8010/.well-known/agent.json</code>.
            </p>
          ) : null}
        </div>
      </article>

      <article className="bin-workbench-card">
        <h3>Register external A2A peer</h3>
        <p className="bin-panel-copy">
          Discover capabilities from an agent&apos;s <code>/.well-known/agent.json</code> card.
          Optional authorization headers are encrypted at rest.
        </p>

        {!canManagePeers ? (
          <p className="bin-panel-copy">
            Workspace viewers have read-only access and cannot register external agents.
          </p>
        ) : (
          <form className="bin-form" onSubmit={onRegister}>
            <label>
              Agent Card URL
              <input
                type="url"
                required
                maxLength={1024}
                value={agentCardUrl}
                onChange={(event) => setAgentCardUrl(event.target.value)}
                placeholder="http://companion-agent:8010/.well-known/agent.json"
              />
            </label>
            <label>
              Display name (optional — defaults to Agent Card name)
              <input
                maxLength={160}
                value={name}
                onChange={(event) => setName(event.target.value)}
                placeholder="Example: Research Companion"
              />
            </label>
            <label>
              Authorization header (optional)
              <input
                type="password"
                autoComplete="new-password"
                maxLength={2048}
                value={authHeader}
                onChange={(event) => setAuthHeader(event.target.value)}
                placeholder="Bearer ..."
              />
            </label>
            <label className="a2a-approval-check">
              <input
                type="checkbox"
                checked={requireApproval}
                onChange={(event) => setRequireApproval(event.target.checked)}
              />
              Require explicit approval before sending workspace context
            </label>
            <button
              type="submit"
              className="bins-primary-button"
              disabled={createMutation.isPending || !agentCardUrl.trim()}
            >
              {createMutation.isPending ? "Discovering…" : "Discover & register peer"}
            </button>
          </form>
        )}
      </article>

      <ConfirmDialog
        open={confirmDelete !== null}
        title={`Delete ${confirmDelete?.name ?? "this A2A peer"}?`}
        description="This external agent peer and its encrypted auth header will be removed immediately."
        confirmLabel="Delete peer"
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
