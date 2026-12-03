import { useMemo, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";

import { CitationPanel } from "@/components/CitationPanel";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { CopyTextButton, MessageContent } from "@/components/MessageContent";
import { RetrievalModeBadge } from "@/components/RetrievalModeBadge";
import { SourcePreviewDrawer } from "@/components/SourcePreviewDrawer";
import { ThinkingPanel } from "@/components/ThinkingPanel";
import { useDeleteSession, useHistoryList, useMessageViewModel, useSessionMessages } from "@/hooks/useChat";
import type { Citation, SessionListItem } from "@/types/chat";

export function HistoryPage() {
  const navigate = useNavigate();
  const { sessionId } = useParams<{ sessionId?: string }>();
  const [previewTarget, setPreviewTarget] = useState<{
    binId: string;
    itemId: string;
    chunkId?: string | null;
  } | null>(null);
  const [pendingDelete, setPendingDelete] = useState<SessionListItem | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [historyQuery, setHistoryQuery] = useState("");
  const history = useHistoryList();
  const detail = useSessionMessages(sessionId);
  const messages = useMessageViewModel(detail.data);
  const deleteSession = useDeleteSession();

  const filteredHistory = useMemo(() => {
    const q = historyQuery.trim().toLowerCase();
    if (!q) return history.items;
    return history.items.filter((item) => item.title.toLowerCase().includes(q));
  }, [history.items, historyQuery]);

  const selected = useMemo(() => history.items.find((item) => item.id === sessionId), [history.items, sessionId]);

  const confirmDelete = async () => {
    if (!pendingDelete) return;
    const targetId = pendingDelete.id;
    setDeleteError(null);
    try {
      await deleteSession.mutateAsync(targetId);
      if (sessionId === targetId) {
        navigate("/history", { replace: true });
      }
    } catch (error) {
      setDeleteError(error instanceof Error ? error.message : "Could not delete session.");
    } finally {
      setPendingDelete(null);
    }
  };

  return (
    <section className="history-layout page-card">
      <aside className="history-sidebar">
        <h2>History</h2>
        <p className="history-note">Read-only transcript view.</p>
        <input
          type="search"
          className="history-search-input"
          aria-label="Search saved conversations"
          placeholder="Filter conversations..."
          value={historyQuery}
          onChange={(event) => setHistoryQuery(event.target.value)}
        />
        {history.error ? (
          <p role="alert" className="bins-inline-error">
            {history.error.message}
          </p>
        ) : null}
        {deleteError ? (
          <p role="alert" className="bins-inline-error">
            {deleteError}
          </p>
        ) : null}
        {history.isLoading ? (
          <div className="route-loading-skeleton" aria-busy="true">
            <div className="skeleton-bar skeleton-line" />
            <div className="skeleton-bar skeleton-line short" />
          </div>
        ) : null}
        {!history.isLoading && !history.error && filteredHistory.length === 0 ? (
          <p className="bins-subtitle">
            {historyQuery.trim() ? "No matching conversations." : "No saved conversations yet."}
          </p>
        ) : null}
        <div className="history-list">
          {filteredHistory.map((item) => (
            <article key={item.id} className={sessionId === item.id ? "history-item is-active" : "history-item"}>
              <Link to={`/history/${item.id}`}>
                <strong>{item.title}</strong>
                <small>{item.lastMessageAt ? new Date(item.lastMessageAt).toLocaleString() : "No messages yet"}</small>
              </Link>
              <button
                type="button"
                onClick={() => {
                  setDeleteError(null);
                  setPendingDelete(item);
                }}
                disabled={deleteSession.isPending}
              >
                Delete
              </button>
            </article>
          ))}
        </div>
      </aside>

      <section className="history-detail" aria-label="Session transcript">
        {sessionId ? (
          <>
            <header className="history-detail-header">
              <h3>{selected?.title ?? "Session"}</h3>
              <Link className="history-continue" to={`/chat/${sessionId}`}>
                Continue session
              </Link>
            </header>
            {detail.error ? (
              <p role="alert" className="bins-inline-error">
                {detail.error.message}
              </p>
            ) : null}
            {detail.isLoading ? <p className="bins-subtitle">Loading transcript…</p> : null}
            <div className="message-list is-readonly">
              {messages.map((message) => (
                <article
                  key={message.id}
                  className={message.role === "assistant" ? "message-row is-assistant" : "message-row is-user"}
                >
                  <header className="message-meta">
                    <strong>{message.role === "assistant" ? "Assistant" : "You"}</strong>
                    <div className="message-meta-actions">
                      {message.role === "assistant" ? <RetrievalModeBadge mode={message.retrieval_mode} /> : null}
                      {message.role === "assistant" && message.content ? (
                        <CopyTextButton text={message.content} />
                      ) : null}
                    </div>
                  </header>
                  {message.role === "assistant" ? (
                    <ThinkingPanel
                      steps={message.thinkingSteps}
                      events={message.timelineEvents}
                    />
                  ) : null}
                  {message.role === "assistant" ? <MessageContent content={message.content} /> : <p>{message.content}</p>}
                  {message.role === "assistant" ? (
                    <CitationPanel
                      citations={message.citationsNormalized}
                      onInspectCitation={(citation: Citation) => {
                        if (citation.bin_id && citation.item_id) {
                          setPreviewTarget({
                            binId: citation.bin_id,
                            itemId: citation.item_id,
                            chunkId: citation.chunk_id,
                          });
                        }
                      }}
                    />
                  ) : null}
                </article>
              ))}
            </div>
            <div className="readonly-composer">
              <textarea
                disabled
                readOnly
                aria-label="Read-only transcript notice"
                value="History is read-only. Use Continue session to keep chatting."
              />
            </div>
          </>
        ) : (
          <div className="history-empty">Select a session from the left to view its read-only transcript.</div>
        )}
      </section>
      <SourcePreviewDrawer
        binId={previewTarget?.binId ?? null}
        itemId={previewTarget?.itemId ?? null}
        chunkId={previewTarget?.chunkId ?? null}
        onClose={() => setPreviewTarget(null)}
      />
      <ConfirmDialog
        open={Boolean(pendingDelete)}
        title="Delete conversation"
        description={
          pendingDelete
            ? `Permanently delete "${pendingDelete.title}" and all of its messages? This cannot be undone.`
            : ""
        }
        confirmLabel="Delete session"
        destructive
        pending={deleteSession.isPending}
        onCancel={() => setPendingDelete(null)}
        onConfirm={() => void confirmDelete()}
      />
    </section>
  );
}
