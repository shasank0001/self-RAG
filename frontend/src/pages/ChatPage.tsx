import { useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";

import { BinPicker } from "@/components/BinPicker";
import { CitationPanel } from "@/components/CitationPanel";
import { CopyTextButton, MessageContent } from "@/components/MessageContent";
import { RetrievalModeBadge } from "@/components/RetrievalModeBadge";
import { SourcePreviewDrawer } from "@/components/SourcePreviewDrawer";
import { ThinkingPanel } from "@/components/ThinkingPanel";
import { apiFetch } from "@/lib/api/client";
import type { A2APeerRecord } from "@/types/a2a";
import type { Citation, RetrievalFilters, RetrievalSourceType, VerificationMode } from "@/types/chat";
import type { MemoryRecord } from "@/types/memoriesAndDigests";
import {
  toStreamError,
  useBins,
  useChatStream,
  useCreateSession,
  useMessageViewModel,
  useSession,
  useSessionMessages,
  useUpdateSessionBins,
} from "@/hooks/useChat";
import { useChatStore } from "@/store/chatStore";

export function ChatPage() {
  const navigate = useNavigate();
  const location = useLocation();
  const { sessionId } = useParams<{ sessionId?: string }>();
  const [draft, setDraft] = useState("");
  const [selectedBinIds, setSelectedBinIds] = useState<string[]>([]);
  const [verificationMode, setVerificationMode] = useState<VerificationMode>("balanced");
  const [sourceTypeFilter, setSourceTypeFilter] = useState<"" | RetrievalSourceType>("");
  const [fileExtFilter, setFileExtFilter] = useState("");
  const [sourceNameFilter, setSourceNameFilter] = useState("");
  const [selectedPeerId, setSelectedPeerId] = useState<string>("");
  const [previewTarget, setPreviewTarget] = useState<{
    binId: string;
    itemId: string;
    chunkId?: string | null;
  } | null>(null);
  const messageListRef = useRef<HTMLDivElement | null>(null);
  const shouldStickToBottomRef = useRef(true);

  const binsQuery = useBins();
  const memoriesQuery = useQuery({
    queryKey: ["memories-summary"],
    queryFn: () => apiFetch<MemoryRecord[]>("/api/v1/memories"),
    retry: false,
  });
  const activeMemoryCount = useMemo(
    () =>
      Array.isArray(memoriesQuery.data)
        ? memoriesQuery.data.filter((item) => item?.enabled).length
        : 0,
    [memoriesQuery.data],
  );
  const peersQuery = useQuery({
    queryKey: ["a2a-peers-chat"],
    queryFn: () => apiFetch<A2APeerRecord[]>("/api/v1/a2a/peers"),
    retry: false,
  });
  const enabledPeers = useMemo(
    () =>
      Array.isArray(peersQuery.data)
        ? peersQuery.data.filter((peer) => peer?.enabled)
        : [],
    [peersQuery.data],
  );
  const sessionQuery = useSession(sessionId);
  const messagesQuery = useSessionMessages(sessionId);
  const createSession = useCreateSession();
  const updateSessionBins = useUpdateSessionBins();
  const { sendMessage, cancelStream, retryFromCursor } = useChatStream();
  const messages = useMessageViewModel(messagesQuery.data);

  const status = useChatStore((state) => state.status);
  const draftAssistantText = useChatStore((state) => state.draftAssistantText);
  const streamCitations = useChatStore((state) => state.citations);
  const streamThinkingSteps = useChatStore((state) => state.thinkingSteps);
  const streamTimelineEvents = useChatStore((state) => state.timelineEvents);
  const lastError = useChatStore((state) => state.lastError);
  const resumeCursor = useChatStore((state) => state.cursor);
  const activeSessionId = useChatStore((state) => state.activeSessionId);
  const setActiveSession = useChatStore((state) => state.setActiveSession);
  const resetStreamState = useChatStore((state) => state.resetStreamState);
  const isExplicitNewChat = new URLSearchParams(location.search).get("new") === "1";

  useEffect(() => {
    if (sessionId || isExplicitNewChat || !activeSessionId) {
      return;
    }

    navigate(`/chat/${activeSessionId}`, { replace: true });
  }, [activeSessionId, isExplicitNewChat, navigate, sessionId]);

  useEffect(() => {
    if (useChatStore.getState().activeSessionId !== (sessionId ?? null)) {
      cancelStream();
      setActiveSession(sessionId ?? null);
      setSelectedPeerId("");
      setSourceTypeFilter("");
      setFileExtFilter("");
      setSourceNameFilter("");
    }
  }, [cancelStream, sessionId, setActiveSession]);

  useEffect(() => {
    return () => {
      cancelStream();
      resetStreamState();
    };
  }, [cancelStream, resetStreamState]);

  useEffect(() => {
    if (!sessionQuery.data) {
      return;
    }
    setSelectedBinIds(sessionQuery.data.last_active_bin_ids);
  }, [sessionQuery.data]);

  useEffect(() => {
    const messageList = messageListRef.current;
    if (!messageList) {
      return;
    }

    shouldStickToBottomRef.current = true;
    messageList.scrollTo({ top: messageList.scrollHeight });
  }, [sessionId]);

  useEffect(() => {
    const messageList = messageListRef.current;
    if (!messageList || !shouldStickToBottomRef.current) {
      return;
    }

    messageList.scrollTo({ top: messageList.scrollHeight, behavior: "smooth" });
  }, [
    draftAssistantText,
    messages.length,
    streamThinkingSteps.length,
    streamTimelineEvents.length,
    streamCitations.length,
  ]);

  const onSelectBins = async (next: string[]) => {
    const previous = selectedBinIds;
    setSelectedBinIds(next);
    if (!sessionId) {
      return;
    }
    try {
      await updateSessionBins.mutateAsync({ sessionId, binIds: next });
    } catch (error) {
      setSelectedBinIds(previous);
      useChatStore.getState().markError(toStreamError(error));
    }
  };

  const activeRetrievalFilters = useMemo<RetrievalFilters | undefined>(() => {
    const next: RetrievalFilters = {};
    if (sourceTypeFilter) next.source_type = sourceTypeFilter;
    if (fileExtFilter) next.file_ext = fileExtFilter;
    if (sourceNameFilter.trim()) next.source_name = sourceNameFilter.trim();
    return Object.keys(next).length > 0 ? next : undefined;
  }, [fileExtFilter, sourceNameFilter, sourceTypeFilter]);

  const activeFilterCount = activeRetrievalFilters ? Object.keys(activeRetrievalFilters).length : 0;

  const clearSourceFilters = () => {
    setSourceTypeFilter("");
    setFileExtFilter("");
    setSourceNameFilter("");
  };

  const onSend = async () => {
    const trimmed = draft.trim();
    if (!trimmed) {
      return;
    }

    let currentSessionId = sessionId;
    try {
      if (!currentSessionId) {
        const created = await createSession.mutateAsync({
          title: trimmed.slice(0, 80),
          initial_bin_ids: selectedBinIds,
          last_active_bin_ids: selectedBinIds,
        });
        currentSessionId = created.id;
        resetStreamState();
        setActiveSession(currentSessionId);
        navigate(`/chat/${currentSessionId}`, { replace: true });
      }

      if (!currentSessionId) {
        return;
      }

      setDraft("");
      await sendMessage({
        sessionId: currentSessionId,
        message: trimmed,
        binIds: selectedBinIds,
        retrievalFilters: activeRetrievalFilters,
        verificationMode,
        delegatePeerId: selectedPeerId || null,
      });
    } catch (error) {
      const payload = toStreamError(error);
      useChatStore.getState().markError(payload);
    }
  };

  const onApproveDelegation = async (peerId: string, originalMessage: string) => {
    const targetSessionId = sessionId ?? activeSessionId;
    if (!targetSessionId || !originalMessage.trim()) return;
    try {
      await sendMessage({
        sessionId: targetSessionId,
        message: originalMessage,
        binIds: selectedBinIds,
        retrievalFilters: activeRetrievalFilters,
        verificationMode,
        delegatePeerId: peerId,
        approveDelegation: true,
      });
    } catch (error) {
      useChatStore.getState().markError(toStreamError(error));
    }
  };

  const isBusy =
    status === "connecting" || status === "streaming" || status === "reconnecting";

  const onRegenerateLatest = async (assistantIndex: number) => {
    const targetSessionId = sessionId ?? activeSessionId;
    if (!targetSessionId || isBusy) return;
    let promptText = "";
    for (let i = assistantIndex - 1; i >= 0; i -= 1) {
      if (messages[i]?.role === "user" && messages[i].content.trim()) {
        promptText = messages[i].content.trim();
        break;
      }
    }
    if (!promptText) return;
    try {
      await sendMessage({
        sessionId: targetSessionId,
        message: promptText,
        binIds: selectedBinIds,
        retrievalFilters: activeRetrievalFilters,
        verificationMode,
        delegatePeerId: selectedPeerId || undefined,
      });
    } catch (error) {
      useChatStore.getState().markError(toStreamError(error));
    }
  };

  const onExportMarkdown = () => {
    if (!messages.length) return;
    const title = sessionQuery.data?.title || "Atlas Chat Transcript";
    const lines: string[] = [`# ${title}`, ""];
    for (const msg of messages) {
      lines.push(`## ${msg.role === "assistant" ? "Assistant" : "User"}`, "");
      lines.push(msg.content.trim(), "");
      if (msg.role === "assistant" && msg.citationsNormalized.length > 0) {
        lines.push("**Sources:**");
        msg.citationsNormalized.forEach((cit, idx) => {
          const num = cit.citation_index ?? idx + 1;
          lines.push(`- [${num}] ${cit.bin_title} — ${cit.item_name}: ${cit.chunk_excerpt}`);
        });
        lines.push("");
      }
    }
    const markdown = lines.join("\n");
    const blob = new Blob([markdown], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    const safeSlug = title.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "conversation";
    link.download = `${safeSlug}.md`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
  };

  const connectionLabel = useMemo(() => {
    if (status === "reconnecting") {
      return "Reconnecting stream...";
    }
    if (status === "connecting") {
      return "Connecting stream...";
    }
    if (status === "offline") {
      return "Stream offline";
    }
    if (status === "error") {
      return "Stream error";
    }
    if (status === "streaming") {
      return "Streaming";
    }
    return "Idle";
  }, [status]);

  const errorReason = useMemo(() => {
    const reason = lastError?.details?.reason;
    if (typeof reason !== "string") {
      return null;
    }
    const trimmed = reason.trim();
    if (!trimmed || trimmed === lastError?.message) {
      return null;
    }
    return trimmed;
  }, [lastError]);

  const onTranscriptScroll = () => {
    const messageList = messageListRef.current;
    if (!messageList) {
      return;
    }

    const distanceFromBottom = messageList.scrollHeight - messageList.scrollTop - messageList.clientHeight;
    shouldStickToBottomRef.current = distanceFromBottom < 120;
  };

  return (
    <section className="chat-layout page-card">
      <aside className="chat-sidebar">
        <div className="chat-sidebar-header">
          <h2>{sessionId ? "Session" : "New chat"}</h2>
          <Link to="/chat?new=1" className="new-chat-link">
            New chat
          </Link>
        </div>
        <section className="chat-sidebar-section">
          <p className="chat-sidebar-label">Session status</p>
          <p className="connection-banner" aria-live="polite">{connectionLabel}</p>
          <div className="chat-memory-pill">
            <span>
              Memory: {activeMemoryCount} active
            </span>
            <Link to="/settings?tab=memories">Manage</Link>
          </div>
        </section>
        {lastError ? (
          <div className="stream-error" role="alert">
            <strong>{lastError.code}</strong>
            <p>{lastError.message}</p>
            {errorReason ? <p className="stream-error-reason">{errorReason}</p> : null}
            {sessionId && resumeCursor ? (
              <button type="button" onClick={() => void retryFromCursor(sessionId)}>
                Retry from cursor
              </button>
            ) : null}
          </div>
        ) : null}
        <section className="chat-sidebar-section">
          <div className="chat-sidebar-section-heading">
            <div>
              <p className="chat-sidebar-label">Knowledge context</p>
              <h3>Active bins</h3>
            </div>
            <Link to="/history" className="history-link">
              History
            </Link>
          </div>
          <BinPicker
            bins={(binsQuery.data ?? []).map((bin) => ({ id: bin.id, title: bin.title, description: bin.description }))}
            selectedBinIds={selectedBinIds}
            onChange={(next) => {
              void onSelectBins(next);
            }}
            disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
          />
          <details className="chat-filter-panel">
            <summary className="chat-filter-summary">
              <span>Filter sources</span>
              {activeFilterCount > 0 ? (
                <span className="chat-filter-count">{activeFilterCount} active</span>
              ) : null}
            </summary>
            <div className="chat-filter-fields">
              {enabledPeers.length > 0 ? (
                <label className="chat-filter-field">
                  <span>Delegate to agent (A2A)</span>
                  <select
                    aria-label="Delegate to A2A agent"
                    value={selectedPeerId}
                    onChange={(event) => setSelectedPeerId(event.target.value)}
                    disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                  >
                    <option value="">None (local Self-RAG only)</option>
                    {enabledPeers.map((peer) => (
                      <option key={peer.id} value={peer.id}>
                        {peer.name}
                        {peer.require_approval ? " (HITL approval)" : ""}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              <label className="chat-filter-field">
                <span>Source type</span>
                <select
                  aria-label="Filter by source type"
                  value={sourceTypeFilter}
                  onChange={(event) =>
                    setSourceTypeFilter(event.target.value as "" | RetrievalSourceType)
                  }
                  disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                >
                  <option value="">All sources</option>
                  <option value="upload">Uploaded files</option>
                  <option value="text">Pasted text</option>
                  <option value="web">Web crawler</option>
                  <option value="notion">Notion</option>
                  <option value="gdrive">Google Drive</option>
                </select>
              </label>
              <label className="chat-filter-field">
                <span>File format</span>
                <select
                  aria-label="Filter by file format"
                  value={fileExtFilter}
                  onChange={(event) => setFileExtFilter(event.target.value)}
                  disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                >
                  <option value="">Any format</option>
                  <option value="md">Markdown (.md)</option>
                  <option value="pdf">PDF (.pdf)</option>
                  <option value="docx">Word (.docx)</option>
                  <option value="pptx">PowerPoint (.pptx)</option>
                  <option value="xlsx">Excel (.xlsx)</option>
                  <option value="csv">CSV (.csv)</option>
                  <option value="html">HTML (.html)</option>
                  <option value="json">JSON (.json)</option>
                  <option value="txt">Plain text (.txt)</option>
                </select>
              </label>
              <label className="chat-filter-field">
                <span>Document name (exact)</span>
                <input
                  type="text"
                  aria-label="Filter by document name"
                  placeholder="e.g. runbook.md"
                  value={sourceNameFilter}
                  onChange={(event) => setSourceNameFilter(event.target.value)}
                  disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                />
              </label>
              {activeFilterCount > 0 ? (
                <button
                  type="button"
                  className="chat-filter-clear"
                  onClick={clearSourceFilters}
                >
                  Clear filters
                </button>
              ) : null}
            </div>
          </details>
        </section>
      </aside>

      <section className="chat-main" aria-label="Chat conversation">
        <header className="chat-thread-header">
          <div>
            <p className="chat-thread-kicker">Conversation</p>
            <h3>{sessionQuery.data?.title ?? (sessionId ? "Loading conversation…" : "New conversation")}</h3>
          </div>
          {messages.length > 0 ? (
            <button
              type="button"
              className="chat-export-button"
              onClick={onExportMarkdown}
            >
              Export Markdown
            </button>
          ) : null}
        </header>
        <div ref={messageListRef} className="message-list" onScroll={onTranscriptScroll}>
          {sessionQuery.error || messagesQuery.error ? (
            <div className="stream-error" role="alert">
              <strong>Could not load conversation</strong>
              <p>{(sessionQuery.error ?? messagesQuery.error)?.message}</p>
            </div>
          ) : null}
          {sessionId && messagesQuery.isLoading && messages.length === 0 ? (
            <section className="chat-empty-state">
              <p className="chat-empty-kicker">Loading</p>
              <h4>Fetching conversation history…</h4>
            </section>
          ) : null}
          {!messagesQuery.isLoading &&
          !sessionQuery.error &&
          !messagesQuery.error &&
          messages.length === 0 &&
          !draftAssistantText &&
          streamThinkingSteps.length === 0 &&
          streamTimelineEvents.length === 0 ? (
            <section className="chat-empty-state">
              <p className="chat-empty-kicker">Ready when you are</p>
              <h4>Start with a direct question.</h4>
              <p>Use selected bins for grounded answers, or leave them empty for parametric mode.</p>
            </section>
          ) : null}
          {messages.map((message, messageIndex) => {
            const isLatestAssistant =
              message.role === "assistant" && messageIndex === messages.length - 1;
            const meta = (message.provider_metadata ?? {}) as {
              grounded?: boolean;
              abstained?: boolean;
              verification_mode?: VerificationMode;
              grounding_unverified?: boolean;
              a2a_approval_required?: {
                peer_id?: string;
                peer_name?: string;
                original_message?: string;
              };
            };
            const isAbstained = Boolean(meta.abstained);
            const isFastUnverified =
              !isAbstained &&
              meta.verification_mode === "fast" &&
              message.retrieval_mode === "grounded";
            const isUnverified =
              !isAbstained &&
              !isFastUnverified &&
              (Boolean(meta.grounding_unverified) ||
                (message.retrieval_mode === "grounded" && meta.grounded === false));
            const isVerified =
              !isAbstained &&
              !isFastUnverified &&
              !isUnverified &&
              message.retrieval_mode === "grounded" &&
              meta.grounded === true;
            const handleInspectCitation = (citation: Citation) => {
              if (citation.bin_id && citation.item_id) {
                setPreviewTarget({
                  binId: citation.bin_id,
                  itemId: citation.item_id,
                  chunkId: citation.chunk_id,
                });
              }
            };
            return (
              <article
                key={message.id}
                className={message.role === "assistant" ? "message-row is-assistant" : "message-row is-user"}
              >
                <header className="message-meta">
                  <strong>{message.role === "assistant" ? "Assistant" : "You"}</strong>
                  <div className="message-meta-actions">
                    {message.role === "assistant" ? <RetrievalModeBadge mode={message.retrieval_mode} /> : null}
                    {message.role === "assistant" && isVerified ? (
                      <span
                        className="verification-badge is-verified"
                        title="Grounded claims verified against retrieved sources."
                      >
                        Verified
                      </span>
                    ) : null}
                    {message.role === "assistant" && isFastUnverified ? (
                      <span
                        className="verification-badge is-fast"
                        title="Fast mode skips hallucination verification for lower latency."
                      >
                        Fast (unverified)
                      </span>
                    ) : null}
                    {message.role === "assistant" && isUnverified ? (
                      <span
                        className="verification-badge is-unverified"
                        title="Grounding check reached max retries; verify claims against the cited sources."
                      >
                        Unverified grounding
                      </span>
                    ) : null}
                    {message.role === "assistant" && isAbstained ? (
                      <span
                        className="verification-badge is-abstained"
                        title="Strict verification abstained because selected bins lacked sufficient grounded evidence."
                      >
                        Abstained
                      </span>
                    ) : null}
                    {message.role === "assistant" && message.content ? (
                      <CopyTextButton text={message.content} />
                    ) : null}
                    {isLatestAssistant && (sessionId || activeSessionId) ? (
                      <button
                        type="button"
                        className="message-copy-button"
                        disabled={isBusy}
                        onClick={() => void onRegenerateLatest(messageIndex)}
                      >
                        Regenerate
                      </button>
                    ) : null}
                  </div>
                </header>
                {message.role === "assistant" ? (
                  <ThinkingPanel
                    steps={message.thinkingSteps}
                    events={message.timelineEvents}
                  />
                ) : null}
                {message.role === "assistant" ? (
                  <MessageContent
                    content={message.content}
                    citations={message.citationsNormalized}
                    onInspectCitation={handleInspectCitation}
                  />
                ) : (
                  <p>{message.content}</p>
                )}
                {message.role === "assistant" &&
                message === messages[messages.length - 1] &&
                typeof meta.a2a_approval_required === "object" &&
                meta.a2a_approval_required?.peer_id ? (
                  <div className="a2a-hitl-card" role="region" aria-label="Agent delegation approval">
                    <button
                      type="button"
                      className="bins-primary-button"
                      disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                      onClick={() => {
                        const req = meta.a2a_approval_required;
                        if (req?.peer_id && req.original_message) {
                          void onApproveDelegation(req.peer_id, req.original_message);
                        }
                      }}
                    >
                      Approve &amp; delegate to {meta.a2a_approval_required.peer_name}
                    </button>
                  </div>
                ) : null}
                {message.role === "assistant" ? (
                  <CitationPanel
                    citations={message.citationsNormalized}
                    onInspectCitation={handleInspectCitation}
                  />
                ) : null}
              </article>
            );
          })}

          {draftAssistantText || streamThinkingSteps.length > 0 || streamTimelineEvents.length > 0 ? (
            <article className="message-row is-assistant is-draft">
              <header className="message-meta">
                <strong>Assistant</strong>
                <RetrievalModeBadge
                  mode={streamCitations.length ? "grounded" : null}
                  pending={selectedBinIds.length > 0}
                />
              </header>
              <ThinkingPanel
                steps={streamThinkingSteps}
                events={streamTimelineEvents}
                isStreaming
              />
              {draftAssistantText ? (
                <MessageContent
                  content={draftAssistantText}
                  citations={streamCitations}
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
              <CitationPanel
                citations={streamCitations}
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
            </article>
          ) : null}
        </div>

        <footer className="composer">
          <textarea
            aria-label="Ask a question about your bins"
            value={draft}
            onChange={(event) => setDraft(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === "Enter" && !event.shiftKey && !event.nativeEvent.isComposing) {
                event.preventDefault();
                const busy =
                  createSession.isPending ||
                  status === "connecting" ||
                  status === "streaming" ||
                  status === "reconnecting";
                if (draft.trim() && !busy) {
                  void onSend();
                }
              }
            }}
            placeholder="Ask a question about your bins..."
            rows={4}
            disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
          />
          <div className="composer-actions">
            <div className="verification-mode-selector" role="group" aria-label="Verification mode">
              {(["fast", "balanced", "strict"] as const).map((mode) => (
                <button
                  key={mode}
                  type="button"
                  className={
                    verificationMode === mode
                      ? "verification-mode-btn is-active"
                      : "verification-mode-btn"
                  }
                  aria-pressed={verificationMode === mode}
                  disabled={status === "connecting" || status === "streaming" || status === "reconnecting"}
                  onClick={() => setVerificationMode(mode)}
                  title={
                    mode === "fast"
                      ? "Fast: single LLM call with reranked retrieval"
                      : mode === "balanced"
                        ? "Balanced: adaptive planner + rerank-gated verification"
                        : "Strict: full verification + mandatory abstention if ungrounded"
                  }
                >
                  {mode === "fast" ? "Fast" : mode === "balanced" ? "Balanced" : "Strict"}
                </button>
              ))}
            </div>
            <button type="button" onClick={onSend} disabled={!draft.trim() || createSession.isPending || status === "connecting" || status === "streaming" || status === "reconnecting"}>
              Send
            </button>
            <button type="button" onClick={cancelStream} disabled={status !== "streaming" && status !== "connecting" && status !== "reconnecting"}>
              Cancel
            </button>
          </div>
          <div className="composer-meta">
            <small>
              {selectedBinIds.length > 0
                ? `${selectedBinIds.length} ${selectedBinIds.length === 1 ? "bin" : "bins"} selected`
                : "No bins selected"}
            </small>
            <small>Enter to send · Shift+Enter for newline</small>
            {activeSessionId ? <small>Saved to history</small> : <small>Starts a new session on send</small>}
          </div>
        </footer>
      </section>
      <SourcePreviewDrawer
        binId={previewTarget?.binId ?? null}
        itemId={previewTarget?.itemId ?? null}
        chunkId={previewTarget?.chunkId ?? null}
        onClose={() => setPreviewTarget(null)}
      />
    </section>
  );
}
