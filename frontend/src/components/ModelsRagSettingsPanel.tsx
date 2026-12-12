import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type FormEvent } from "react";

import { fetchAISettings, updateAISettings } from "@/lib/api/aiSettings";
import { useWorkspace } from "@/lib/workspace/context";
import type {
  AISettingsUpdatePayload,
  ApiKeyProviderName,
} from "@/types/aiSettings";
import type { VerificationMode } from "@/types/chat";

const LLM_PROVIDER_OPTIONS: Array<{ value: string; label: string; placeholderModel: string }> = [
  { value: "", label: "Server default (env / config.yaml)", placeholderModel: "" },
  { value: "openrouter", label: "OpenRouter", placeholderModel: "openai/gpt-5.4-mini" },
  { value: "openai", label: "OpenAI", placeholderModel: "gpt-4o-mini" },
  { value: "anthropic", label: "Anthropic (Claude)", placeholderModel: "claude-3-5-haiku-latest" },
  { value: "gemini", label: "Google Gemini", placeholderModel: "gemini-2.5-flash" },
  { value: "cerebras", label: "Cerebras", placeholderModel: "llama-3.3-70b" },
  { value: "ollama", label: "Ollama (Local)", placeholderModel: "llama3.2" },
  { value: "openai_compatible", label: "OpenAI-Compatible (vLLM / LM Studio / Groq)", placeholderModel: "Qwen/Qwen2.5-7B-Instruct" },
];

const RERANKER_OPTIONS: Array<{ value: string; label: string }> = [
  { value: "", label: "Server default" },
  { value: "onnx", label: "Local ONNX (FlashRank / BGE)" },
  { value: "cohere", label: "Cohere Rerank" },
  { value: "jina", label: "Jina Rerank" },
  { value: "lexical", label: "Lexical (Lightweight)" },
  { value: "none", label: "None (Disabled)" },
];

const API_KEY_ITEMS: Array<{ key: ApiKeyProviderName; label: string }> = [
  { key: "openai", label: "OpenAI" },
  { key: "anthropic", label: "Anthropic" },
  { key: "gemini", label: "Google Gemini" },
  { key: "openrouter", label: "OpenRouter" },
  { key: "cerebras", label: "Cerebras" },
  { key: "cohere", label: "Cohere (Reranker)" },
  { key: "jina", label: "Jina (Reranker)" },
  { key: "openai_compatible", label: "OpenAI-Compatible (Optional)" },
];

export function ModelsRagSettingsPanel() {
  const { workspace } = useWorkspace();
  const queryClient = useQueryClient();

  const settingsQuery = useQuery({
    queryKey: ["ai-settings", workspace?.id ?? "personal"],
    queryFn: fetchAISettings,
  });

  const [llmProvider, setLlmProvider] = useState("");
  const [llmModel, setLlmModel] = useState("");
  const [llmBaseUrl, setLlmBaseUrl] = useState("");
  const [rerankerProvider, setRerankerProvider] = useState("");
  const [rerankerModel, setRerankerModel] = useState("");
  const [verificationMode, setVerificationMode] = useState<VerificationMode>("balanced");
  const [topK, setTopK] = useState("");
  const [apiKeyDrafts, setApiKeyDrafts] = useState<Record<string, string>>({});
  const [clearedKeys, setClearedKeys] = useState<Record<string, boolean>>({});
  const [notice, setNotice] = useState("");

  useEffect(() => {
    const data = settingsQuery.data;
    if (!data) return;
    setLlmProvider(data.llm_provider ?? "");
    setLlmModel(data.llm_model ?? "");
    setLlmBaseUrl(data.llm_base_url ?? "");
    setRerankerProvider(data.reranker_provider ?? "");
    setRerankerModel(data.reranker_model ?? "");
    setVerificationMode(data.default_verification_mode ?? "balanced");
    setTopK(data.retrieval_top_k != null ? String(data.retrieval_top_k) : "");
    setApiKeyDrafts({});
    setClearedKeys({});
  }, [settingsQuery.data]);

  const saveMutation = useMutation({
    mutationFn: (payload: AISettingsUpdatePayload) => updateAISettings(payload),
    onSuccess: (updated) => {
      queryClient.setQueryData(
        ["ai-settings", workspace?.id ?? "personal"],
        updated,
      );
      setApiKeyDrafts({});
      setClearedKeys({});
      setNotice("Models & RAG pipeline settings saved.");
    },
  });

  const data = settingsQuery.data;
  const canManage = data?.can_manage ?? true;
  const selectedProviderMeta = LLM_PROVIDER_OPTIONS.find(
    (item) => item.value === llmProvider,
  );

  const onSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setNotice("");
    const apiKeysPayload: Record<string, string> = {};
    for (const item of API_KEY_ITEMS) {
      if (clearedKeys[item.key]) {
        apiKeysPayload[item.key] = "";
      } else if (apiKeyDrafts[item.key]?.trim()) {
        apiKeysPayload[item.key] = apiKeyDrafts[item.key].trim();
      }
    }

    const parsedTopK = topK.trim() ? Number.parseInt(topK.trim(), 10) : null;
    const payload: AISettingsUpdatePayload = {
      llm_provider: llmProvider || null,
      llm_model: llmModel.trim() || null,
      llm_base_url: llmBaseUrl.trim() || null,
      reranker_provider: rerankerProvider || null,
      reranker_model: rerankerModel.trim() || null,
      default_verification_mode: verificationMode,
      retrieval_top_k:
        parsedTopK !== null && Number.isFinite(parsedTopK) ? parsedTopK : null,
      ...(Object.keys(apiKeysPayload).length > 0
        ? { api_keys: apiKeysPayload }
        : {}),
    };
    saveMutation.mutate(payload);
  };

  if (settingsQuery.isLoading) {
    return (
      <article className="bin-workbench-card" aria-busy="true">
        <h3>Models &amp; RAG Pipeline</h3>
        <p className="bin-panel-copy">Loading active AI configuration…</p>
      </article>
    );
  }

  if (settingsQuery.error) {
    return (
      <article className="bin-workbench-card">
        <h3>Models &amp; RAG Pipeline</h3>
        <p className="bins-inline-error" role="alert">
          {settingsQuery.error.message}
        </p>
      </article>
    );
  }

  return (
    <div className="company-two-column">
      <article className="bin-workbench-card">
        <h3>Models &amp; RAG Pipeline</h3>
        <p className="bin-panel-copy">
          {data?.scope === "workspace"
            ? "Configure LLM providers, encrypted API keys, reranking, and default Self-RAG verification for this workspace without restarting containers."
            : "Override your personal LLM provider, encrypted API keys, reranker, and default Self-RAG verification mode."}
        </p>

        {!canManage ? (
          <p className="company-notice" role="status">
            Only workspace owners and admins can edit these settings. Showing
            effective configuration below.
          </p>
        ) : null}

        {saveMutation.error ? (
          <p className="bins-inline-error" role="alert">
            {saveMutation.error.message}
          </p>
        ) : null}
        {notice ? (
          <p className="company-notice" role="status">
            {notice}
          </p>
        ) : null}

        <form className="bin-form" onSubmit={onSubmit}>
          <label>
            <span>LLM Provider</span>
            <select
              aria-label="LLM Provider"
              value={llmProvider}
              disabled={!canManage}
              onChange={(event) => setLlmProvider(event.target.value)}
            >
              {LLM_PROVIDER_OPTIONS.map((opt) => (
                <option key={opt.value || "default"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label>
            <span>LLM Model</span>
            <input
              aria-label="LLM Model"
              type="text"
              value={llmModel}
              disabled={!canManage}
              onChange={(event) => setLlmModel(event.target.value)}
              placeholder={
                selectedProviderMeta?.placeholderModel ||
                data?.effective_llm_model ||
                "e.g. gpt-4o-mini"
              }
              maxLength={160}
            />
          </label>

          <label>
            <span>Custom Base URL (optional — for vLLM, LM Studio, Ollama, or proxies)</span>
            <input
              aria-label="Custom Base URL"
              type="url"
              value={llmBaseUrl}
              disabled={!canManage}
              onChange={(event) => setLlmBaseUrl(event.target.value)}
              placeholder="http://localhost:8001/v1"
              maxLength={512}
            />
          </label>

          <label>
            <span>Reranker Provider</span>
            <select
              aria-label="Reranker Provider"
              value={rerankerProvider}
              disabled={!canManage}
              onChange={(event) => setRerankerProvider(event.target.value)}
            >
              {RERANKER_OPTIONS.map((opt) => (
                <option key={opt.value || "default"} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label>
            <span>Default Verification Mode</span>
            <select
              aria-label="Default Verification Mode"
              value={verificationMode}
              disabled={!canManage}
              onChange={(event) =>
                setVerificationMode(event.target.value as VerificationMode)
              }
            >
              <option value="fast">Fast — 1 LLM call, lowest latency</option>
              <option value="balanced">
                Balanced — rerank-gated grading + verification
              </option>
              <option value="strict">
                Strict — full verification + mandatory abstention
              </option>
            </select>
          </label>

          <label>
            <span>Retrieval Top-K per Bin (1–50)</span>
            <input
              aria-label="Retrieval Top-K"
              type="number"
              min={1}
              max={50}
              value={topK}
              disabled={!canManage}
              onChange={(event) => setTopK(event.target.value)}
              placeholder={String(data?.effective_retrieval_top_k ?? 5)}
            />
          </label>

          <fieldset className="ai-keys-fieldset">
            <legend>Encrypted Provider API Keys</legend>
            <p className="bin-panel-copy">
              Keys are encrypted at rest with Fernet and never displayed again.
              Leave blank to keep existing keys.
            </p>
            <div className="ai-keys-grid">
              {API_KEY_ITEMS.map((item) => {
                const isStored = Boolean(data?.configured_keys?.[item.key]);
                const isEnv = Boolean(data?.env_keys?.[item.key]);
                const markedClear = Boolean(clearedKeys[item.key]);
                return (
                  <div key={item.key} className="ai-key-row">
                    <div className="ai-key-row-head">
                      <span>{item.label}</span>
                      <div className="ai-key-pills">
                        {isStored && !markedClear ? (
                          <span className="status-pill status-pill--ok">
                            Configured
                          </span>
                        ) : null}
                        {markedClear ? (
                          <span className="status-pill status-pill--warn">
                            Will clear on save
                          </span>
                        ) : null}
                        {!isStored && isEnv ? (
                          <span className="status-pill">Env default</span>
                        ) : null}
                      </div>
                    </div>
                    <div className="ai-key-row-inputs">
                      <input
                        type="password"
                        autoComplete="new-password"
                        aria-label={`${item.label} API Key`}
                        disabled={!canManage}
                        value={apiKeyDrafts[item.key] ?? ""}
                        onChange={(event) => {
                          const next = event.target.value;
                          setApiKeyDrafts((prev) => ({
                            ...prev,
                            [item.key]: next,
                          }));
                          if (next) {
                            setClearedKeys((prev) => ({
                              ...prev,
                              [item.key]: false,
                            }));
                          }
                        }}
                        placeholder={
                          isStored
                            ? "•••••••• (saved — enter new key to replace)"
                            : "Enter API key"
                        }
                      />
                      {canManage && isStored ? (
                        <button
                          type="button"
                          className="bins-secondary-button"
                          onClick={() => {
                            setClearedKeys((prev) => ({
                              ...prev,
                              [item.key]: !prev[item.key],
                            }));
                            setApiKeyDrafts((prev) => ({
                              ...prev,
                              [item.key]: "",
                            }));
                          }}
                        >
                          {markedClear ? "Undo" : "Clear"}
                        </button>
                      ) : null}
                    </div>
                  </div>
                );
              })}
            </div>
          </fieldset>

          {canManage ? (
            <button
              type="submit"
              className="bins-primary-button"
              disabled={saveMutation.isPending}
            >
              {saveMutation.isPending ? "Saving…" : "Save AI settings"}
            </button>
          ) : null}
        </form>
      </article>

      <article className="bin-workbench-card">
        <h3>Active Runtime Summary</h3>
        <p className="bin-panel-copy">
          Effective settings currently applied to chat turns after merging saved
          overrides with server environment defaults.
        </p>
        <dl className="ai-summary-list">
          <div>
            <dt>LLM</dt>
            <dd>
              <code>
                {data?.effective_llm_provider}/{data?.effective_llm_model}
              </code>
            </dd>
          </div>
          <div>
            <dt>Embeddings</dt>
            <dd>
              <code>
                {data?.effective_embedding_provider}/
                {data?.effective_embedding_model} (
                {data?.effective_embedding_dimensions}d)
              </code>
            </dd>
          </div>
          <div>
            <dt>Reranker</dt>
            <dd>
              <code>
                {data?.effective_reranker_provider} (
                {data?.effective_reranker_model})
              </code>
            </dd>
          </div>
          <div>
            <dt>Default Verification</dt>
            <dd>
              <code>{data?.default_verification_mode}</code>
            </dd>
          </div>
          <div>
            <dt>Retrieval Top-K</dt>
            <dd>
              <code>{data?.effective_retrieval_top_k}</code>
            </dd>
          </div>
        </dl>
      </article>
    </div>
  );
}
