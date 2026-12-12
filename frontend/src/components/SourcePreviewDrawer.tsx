import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { apiDownload, apiFetch } from "@/lib/api/client";
import { trapFocusKeyDown } from "@/lib/focusTrap";
import type { DocumentPreviewResponse } from "@/types/chat";

type SourcePreviewDrawerProps = {
  binId: string | null;
  itemId: string | null;
  chunkId?: string | null;
  onClose: () => void;
};

export function SourcePreviewDrawer({
  binId,
  itemId,
  chunkId,
  onClose,
}: SourcePreviewDrawerProps) {
  const open = Boolean(binId && itemId);
  const [showVersions, setShowVersions] = useState(false);
  const drawerRef = useRef<HTMLElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const highlightedRef = useRef<HTMLElement | null>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  const previewQuery = useQuery({
    queryKey: ["document-preview", binId, itemId, chunkId ?? null],
    enabled: open,
    queryFn: () => {
      const params = new URLSearchParams();
      if (chunkId) params.set("chunk_id", chunkId);
      const query = params.toString();
      return apiFetch<DocumentPreviewResponse>(
        `/api/v1/bins/${binId}/documents/${itemId}/preview${query ? `?${query}` : ""}`,
      );
    },
  });

  const download = useMutation({
    mutationFn: () => {
      if (!binId || !itemId || !previewQuery.data) {
        return Promise.resolve();
      }
      return apiDownload(
        `/api/v1/bins/${binId}/documents/${itemId}/download`,
        previewQuery.data.name,
      );
    },
  });

  useEffect(() => {
    if (!open) return;
    const previouslyFocused = document.activeElement as HTMLElement | null;
    setShowVersions(false);
    closeButtonRef.current?.focus();
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        onCloseRef.current();
        return;
      }
      trapFocusKeyDown(drawerRef.current, event);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      previouslyFocused?.focus?.();
    };
  }, [open, binId, itemId]);

  useEffect(() => {
    if (previewQuery.data?.highlighted_chunk_id && highlightedRef.current?.scrollIntoView) {
      highlightedRef.current.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [previewQuery.data]);

  if (!open) return null;

  const doc = previewQuery.data;

  return (
    <div
      className="source-drawer-backdrop"
      role="presentation"
      onClick={(event) => {
        if (event.target === event.currentTarget) onClose();
      }}
    >
      <aside
        ref={drawerRef}
        className="source-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="Source preview"
      >
        <header className="source-drawer-header">
          <div className="source-drawer-title-group">
            <span className="bin-step-kicker">Source preview</span>
            <h3>{doc?.name ?? "Loading source…"}</h3>
            {doc ? (
              <p className="source-drawer-meta">
                <span className="doc-version-badge">v{doc.version}</span>
                <span>{doc.status}</span>
                <span>{doc.chunk_count} chunks</span>
                <span>Updated {new Date(doc.updated_at).toLocaleDateString()}</span>
              </p>
            ) : null}
          </div>
          <div className="source-drawer-actions">
            {doc ? (
              <button
                type="button"
                disabled={download.isPending}
                onClick={() => download.mutate()}
              >
                Download
              </button>
            ) : null}
            <button
              ref={closeButtonRef}
              type="button"
              onClick={onClose}
              aria-label="Close source preview"
            >
              Close
            </button>
          </div>
        </header>

        <div className="source-drawer-body">
          {previewQuery.isLoading ? <p>Loading document content…</p> : null}
          {previewQuery.error || download.error ? (
            <p role="alert" className="bins-inline-error">
              {(previewQuery.error ?? download.error)?.message}
            </p>
          ) : null}

          {doc?.change_note ? (
            <p className="source-change-note">
              Latest change note: {doc.change_note}
            </p>
          ) : null}

          {doc && doc.versions.length > 0 ? (
            <section className="source-versions-section">
              <button
                type="button"
                className="source-versions-toggle"
                aria-expanded={showVersions}
                onClick={() => setShowVersions((value) => !value)}
              >
                {showVersions
                  ? `Hide version history (${doc.versions.length})`
                  : `Version history (${doc.versions.length})`}
              </button>
              {showVersions ? (
                <ul className="source-versions-list">
                  {doc.versions.map((version) => (
                    <li key={version.id}>
                      <div>
                        <strong>v{version.version_number}</strong> ·{" "}
                        <span>{version.source_name}</span>
                        {version.change_note ? (
                          <p className="source-version-note">{version.change_note}</p>
                        ) : null}
                      </div>
                      <span className="source-version-meta">
                        {version.status} ·{" "}
                        {new Date(version.created_at).toLocaleDateString()}
                      </span>
                    </li>
                  ))}
                </ul>
              ) : null}
            </section>
          ) : null}

          {doc && doc.chunks.length > 0 ? (
            <div className="source-chunks-list">
              {doc.chunks.map((chunk) => {
                const isHighlighted =
                  Boolean(doc.highlighted_chunk_id) &&
                  chunk.chunk_id === doc.highlighted_chunk_id;
                return (
                  <article
                    key={chunk.chunk_id}
                    ref={isHighlighted ? highlightedRef : undefined}
                    className={
                      isHighlighted
                        ? "source-chunk is-highlighted"
                        : "source-chunk"
                    }
                  >
                    <header className="source-chunk-header">
                      <span>Passage {chunk.chunk_index + 1}</span>
                      {isHighlighted ? (
                        <span className="source-cited-tag">Cited passage</span>
                      ) : null}
                    </header>
                    <p>{chunk.text}</p>
                  </article>
                );
              })}
            </div>
          ) : null}

          {doc && doc.chunks.length === 0 ? (
            <div className="bins-empty-state">
              <strong>Preview unavailable yet</strong>
              <p>
                This document has not produced readable text chunks yet. Wait for
                ingestion to finish or download the original file.
              </p>
            </div>
          ) : null}
        </div>
      </aside>
    </div>
  );
}
