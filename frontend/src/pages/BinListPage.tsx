import { BinDetails } from "@/components/BinDetails";
import { useWorkspace } from "@/lib/workspace/context";
import { useQueries } from "@tanstack/react-query";
import {
  type ChangeEvent,
  type FormEvent,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { Link } from "react-router-dom";

import { apiFetch } from "@/lib/api/client";
import type { IngestionStatusResponse } from "@/types/chat";
import { useBins, useCreateBin, useUploadBinFile } from "@/hooks/useChat";

type LocalUploadEntry = {
  jobId: string;
  itemId: string;
  binId: string;
  fileName: string;
};

export function BinListPage() {
  const { workspace } = useWorkspace();
  const canCreate = workspace?.role !== "viewer";
  const [visibility, setVisibility] = useState<
    "private" | "workspace" | "restricted"
  >("private");
  const [showCreate, setShowCreate] = useState(false);
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState("all");
  const [offset, setOffset] = useState(0);
  const [debouncedSearch, setDebouncedSearch] = useState("");
  useEffect(() => {
    const timer = setTimeout(() => {
      setDebouncedSearch(search.trim());
      setOffset(0);
    }, 250);
    return () => clearTimeout(timer);
  }, [search]);
  const binsQuery = useBins({
    search: debouncedSearch,
    visibility: filter,
    offset,
  });
  const emptyCreate =
    !binsQuery.isLoading &&
    !binsQuery.error &&
    !binsQuery.data?.length &&
    !search &&
    filter === "all" &&
    offset === 0;
  const createBin = useCreateBin();
  const uploadBinFile = useUploadBinFile();
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const [selectedBinId, setSelectedBinId] = useState<string | null>(null);
  const [binTitle, setBinTitle] = useState("");
  const [binDescription, setBinDescription] = useState("");
  const [contextualRetrieval, setContextualRetrieval] = useState(false);
  const [pendingFiles, setPendingFiles] = useState<File[]>([]);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const [uploadErrors, setUploadErrors] = useState<string[]>([]);
  const [recentUploads, setRecentUploads] = useState<LocalUploadEntry[]>([]);

  const filteredBins = useMemo(
    () =>
      (binsQuery.error ? [] : (binsQuery.data ?? [])).filter(
        (bin) =>
          (filter === "all" || (bin.visibility ?? "private") === filter) &&
          `${bin.title} ${bin.description ?? ""}`
            .toLowerCase()
            .includes(search.trim().toLowerCase()),
      ),
    [binsQuery.data, binsQuery.error, filter, search],
  );

  useEffect(() => {
    const bins = binsQuery.data ?? [];
    if (!bins.length) {
      setSelectedBinId(null);
      return;
    }

    if (!selectedBinId || !bins.some((bin) => bin.id === selectedBinId)) {
      setSelectedBinId(bins[0].id);
    }
  }, [binsQuery.data, selectedBinId]);

  const selectedBin = useMemo(
    () =>
      (binsQuery.data ?? []).find((bin) => bin.id === selectedBinId) ?? null,
    [binsQuery.data, selectedBinId],
  );

  const uploadQueries = useQueries({
    queries: recentUploads.map((entry) => ({
      queryKey: ["ingestion-job", entry.jobId],
      queryFn: () =>
        apiFetch<IngestionStatusResponse>(
          `/api/v1/ingestion/jobs/${entry.jobId}`,
        ),
      refetchInterval: (query: {
        state: { data?: IngestionStatusResponse };
      }) => {
        const status = query.state.data?.status;
        return status === "succeeded" || status === "failed" ? false : 2000;
      },
      staleTime: 0,
      retry: 1,
    })),
  });

  const uploadStatusMap = useMemo(
    () =>
      Object.fromEntries(
        recentUploads.map((entry, index) => [
          entry.jobId,
          uploadQueries[index]?.data ?? null,
        ]),
      ) as Record<string, IngestionStatusResponse | null>,
    [recentUploads, uploadQueries],
  );

  const onCreateBin = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const title = binTitle.trim();
    if (!title) {
      return;
    }

    try {
      const created = await createBin.mutateAsync({
        title,
        description: binDescription.trim() || null,
        visibility,
        contextual_retrieval_enabled: contextualRetrieval,
      });
      setBinTitle("");
      setBinDescription("");
      setContextualRetrieval(false);
      setSelectedBinId(created.id);
      setShowCreate(false);
    } catch {
      /* The mutation displays the server error while retaining the form. */
    }
  };

  const onPickFiles = (event: ChangeEvent<HTMLInputElement>) => {
    setUploadErrors([]);
    setPendingFiles(Array.from(event.target.files ?? []));
  };

  const onUploadFiles = async () => {
    if (!selectedBin || pendingFiles.length === 0) {
      return;
    }

    setUploadErrors([]);
    const createdEntries: LocalUploadEntry[] = [];
    const failedFiles: File[] = [];
    const failedMessages: string[] = [];
    for (const file of pendingFiles) {
      try {
        const result = await uploadBinFile.mutateAsync({
          binId: selectedBin.id,
          file,
        });
        createdEntries.push({
          jobId: result.job_id,
          itemId: result.item_id,
          binId: result.bin_id,
          fileName: file.name,
        });
      } catch (error) {
        failedFiles.push(file);
        const detail = error instanceof Error ? error.message : "Upload failed";
        failedMessages.push(`${file.name}: ${detail}`);
      }
    }

    setRecentUploads((current) =>
      [...createdEntries.reverse(), ...current].slice(0, 12),
    );
    setPendingFiles(failedFiles);
    setUploadErrors(failedMessages);
    if (fileInputRef.current) {
      fileInputRef.current.value = "";
    }
  };

  return (
    <section className="bins-page page-card">
      <header className="bins-header">
        <div>
          <span className="bin-step-kicker">
            {workspace?.name ?? "Personal workspace"}
          </span>
          <h2>Bins</h2>
          <p className="bins-subtitle">
            Find your team’s knowledge, add documents, and ask questions with
            sources.
          </p>
        </div>
        <div className="company-row-actions">
          {canCreate ? (
            <button
              className="bins-primary-button secondary"
              onClick={() => setShowCreate((value) => !value)}
            >
              {showCreate ? "Close form" : "Create bin"}
            </button>
          ) : null}
          <Link to="/chat" className="bins-cta">
            Start chat
          </Link>
        </div>
      </header>

      {showCreate || emptyCreate ? (
        <section className="bins-flow bins-create-flow">
          {showCreate || emptyCreate ? (
            <article className="bin-workbench-card bin-create-card">
              <div className="bin-step-kicker">Step 1</div>
              <h3>Create a bin</h3>
              <p className="bin-panel-copy">
                Keep related documents together. Choose who can use the
                collection; new bins start private.
              </p>
              {canCreate ? (
                <form
                  className="bin-form"
                  onSubmit={(event) => void onCreateBin(event)}
                >
                  <label>
                    <span>Bin title</span>
                    <input
                      value={binTitle}
                      onChange={(event) => setBinTitle(event.target.value)}
                      placeholder="Example: HR policies"
                      maxLength={80}
                    />
                  </label>
                  <label>
                    <span>Description</span>
                    <textarea
                      value={binDescription}
                      onChange={(event) =>
                        setBinDescription(event.target.value)
                      }
                      placeholder="What belongs in this bin?"
                      rows={3}
                      maxLength={240}
                    />
                  </label>
                  {workspace ? (
                    <label>
                      <span>Who can access?</span>
                      <select
                        value={visibility}
                        onChange={(event) =>
                          setVisibility(event.target.value as typeof visibility)
                        }
                      >
                        <option value="private">Private — only you</option>
                        <option value="workspace">Company — all members</option>
                        <option value="restricted">
                          Restricted — choose people after creating
                        </option>
                      </select>
                    </label>
                  ) : null}
                  <label className="bin-checkbox-label">
                    <input
                      type="checkbox"
                      checked={contextualRetrieval}
                      onChange={(event) =>
                        setContextualRetrieval(event.target.checked)
                      }
                    />
                    <span>
                      Enable Contextual Retrieval (adds LLM context prefix per
                      chunk at ingest)
                    </span>
                  </label>
                  <button
                    type="submit"
                    className="bins-primary-button"
                    disabled={!binTitle.trim() || createBin.isPending}
                  >
                    {createBin.isPending ? "Creating..." : "Create bin"}
                  </button>
                </form>
              ) : (
                <p className="company-notice">
                  Your viewer role lets you read shared documents and ask
                  questions. Ask a contributor to create or update a bin.
                </p>
              )}
              {createBin.error ? (
                <p className="bins-inline-error">{createBin.error.message}</p>
              ) : null}
            </article>
          ) : null}
        </section>
      ) : null}
      <section className="bins-section">
        <div className="bins-section-heading">
          <h3>{workspace ? "Available bins" : "Your bins"}</h3>
          <span>{filteredBins.length} shown</span>
        </div>
        <div className="company-inline-form bin-filters">
          <label>
            Find a bin
            <input
              type="search"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              placeholder="Search titles and descriptions"
            />
          </label>
          <label>
            Visibility
            <select
              value={filter}
              onChange={(event) => {
                setFilter(event.target.value);
                setOffset(0);
              }}
            >
              <option value="all">All accessible</option>
              <option value="private">Private</option>
              <option value="workspace">Company</option>
              <option value="restricted">Restricted</option>
            </select>
          </label>
        </div>
        {binsQuery.error ? (
          <p role="alert" className="bins-inline-error">
            {binsQuery.error.message}
          </p>
        ) : null}
        <div className="bins-grid">
          {filteredBins.map((bin) => (
              <button
                key={bin.id}
                type="button"
                className={`bin-card ${selectedBinId === bin.id ? "is-selected" : ""}`}
                onClick={() => setSelectedBinId(bin.id)}
              >
                <div className="bin-card-header">
                  <h4>{bin.title}</h4>
                  {selectedBinId === bin.id ? (
                    <span className="bin-card-badge">Selected</span>
                  ) : null}
                </div>
                <p>{bin.description || "No description yet."}</p>
                <small>
                  {bin.visibility === "workspace"
                    ? "Company"
                    : bin.visibility === "restricted"
                      ? "Restricted"
                      : "Private"}{" "}
                  · {bin.can_edit ? "Can contribute" : "Read only"}
                </small>
              </button>
            ))}
        </div>
        <div className="company-row-actions">
          <button
            type="button"
            className="company-page-button"
            disabled={!offset}
            onClick={() => setOffset((value) => Math.max(0, value - 50))}
          >
            Previous bins
          </button>
          <button
            type="button"
            className="company-page-button"
            disabled={(binsQuery.data?.length ?? 0) < 50}
            onClick={() => setOffset((value) => value + 50)}
          >
            More bins
          </button>
        </div>
        {!binsQuery.isLoading && !binsQuery.error && filteredBins.length === 0 ? (
          <div className="bins-empty-state">
            <strong>
              {search || filter !== "all" ? "No matching bins" : "No bins yet"}
            </strong>
            <p>
              {canCreate
                ? "Create a bin above, then add documents."
                : "Your company has not shared any bins with you yet."}
            </p>
          </div>
        ) : null}
      </section>

      {selectedBin && !binsQuery.error ? (
        <BinDetails key={selectedBin.id} bin={selectedBin} />
      ) : null}

      <section className="bins-flow">
        <article className="bin-workbench-card bin-upload-card">
          <div className="bin-step-kicker">Step 2</div>
          <h3>Upload files</h3>
          {selectedBin?.can_edit ? (
            <>
              <p className="bin-panel-copy">
                Adding files to <strong>{selectedBin.title}</strong> makes
                grounded responses available in chat.
              </p>
              <label
                className={isDraggingFiles ? "bin-file-picker is-dragging" : "bin-file-picker"}
                onDragOver={(event) => {
                  event.preventDefault();
                  setIsDraggingFiles(true);
                }}
                onDragLeave={() => setIsDraggingFiles(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setIsDraggingFiles(false);
                  const allDropped = Array.from(event.dataTransfer.files ?? []);
                  const supportedExtRe = /\.(pdf|docx|pptx|xlsx|csv|html|htm|json|txt|md|markdown)$/i;
                  const supported = allDropped.filter((file) =>
                    supportedExtRe.test(file.name),
                  );
                  const rejected = allDropped.filter(
                    (file) => !supportedExtRe.test(file.name),
                  );
                  if (rejected.length > 0) {
                    setUploadErrors(
                      rejected.map(
                        (file) =>
                          `${file.name}: unsupported file type (use PDF, DOCX, PPTX, XLSX, CSV, HTML, JSON, TXT, or MD).`,
                      ),
                    );
                  } else {
                    setUploadErrors([]);
                  }
                  if (supported.length > 0) {
                    setPendingFiles(supported);
                  }
                }}
              >
                <span>{isDraggingFiles ? "Drop files to stage for upload" : "Choose or drag & drop files"}</span>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".pdf,.docx,.pptx,.xlsx,.csv,.html,.htm,.json,.txt,.md,.markdown"
                  multiple
                  onChange={onPickFiles}
                />
              </label>
              <p className="bin-upload-hint">
                PDF, DOCX, PPTX, XLSX, CSV, HTML, JSON, TXT, and MD files · up to 15 MB each with the default
                server configuration.
              </p>
              {pendingFiles.length ? (
                <div className="bin-file-list">
                  {pendingFiles.map((file) => (
                    <span
                      key={`${file.name}-${file.size}`}
                      className="bin-file-pill"
                    >
                      {file.name}
                    </span>
                  ))}
                </div>
              ) : null}
              <button
                type="button"
                className="bins-primary-button"
                onClick={() => void onUploadFiles()}
                disabled={pendingFiles.length === 0 || uploadBinFile.isPending}
              >
                {uploadBinFile.isPending
                  ? "Queueing upload..."
                  : "Upload to selected bin"}
              </button>
            </>
          ) : (
            <p className="bin-panel-copy">
              {selectedBin
                ? "You have read-only access to this bin. Its documents are available below and in chat."
                : "Create or select a bin to add documents."}
            </p>
          )}
          {uploadErrors.length > 0 ? (
            <div role="alert" className="bins-inline-error">
              {uploadErrors.map((msg) => (
                <p key={msg}>{msg}</p>
              ))}
            </div>
          ) : uploadBinFile.error ? (
            <p role="alert" className="bins-inline-error">{uploadBinFile.error.message}</p>
          ) : null}
        </article>
      </section>

      <section className="bins-section">
        <div className="bins-section-heading">
          <h3>Recent uploads</h3>
          <span>Live ingestion status</span>
        </div>
        {recentUploads.length ? (
          <div className="upload-status-list">
            {recentUploads.map((entry) => {
              const status = uploadStatusMap[entry.jobId];
              return (
                <article key={entry.jobId} className="upload-status-card">
                  <div className="upload-status-header">
                    <strong>{entry.fileName}</strong>
                    <span
                      className={`upload-status-badge is-${status?.status ?? "queued"}`}
                    >
                      {status?.status ?? "queued"}
                    </span>
                  </div>
                  <p>
                    Bin:{" "}
                    {(binsQuery.data ?? []).find(
                      (bin) => bin.id === entry.binId,
                    )?.title ?? "Selected bin"}
                  </p>
                  <small>Job: {entry.jobId}</small>
                  {status?.last_error ? (
                    <p className="bins-inline-error">{status.last_error}</p>
                  ) : null}
                </article>
              );
            })}
          </div>
        ) : (
          <div className="bins-empty-state">
            <strong>No uploads queued yet</strong>
            <p>
              When you upload a file, its ingestion job status will appear here.
            </p>
          </div>
        )}
      </section>

      <div className="bins-next-step">
        <span>Step 3</span>
        <p>
          After at least one file finishes ingesting, open chat and select that
          bin for grounded answers.
        </p>
      </div>
    </section>
  );
}
