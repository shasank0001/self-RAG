import type { VerificationMode } from "@/types/chat";

export type LLMProviderName =
  | "openrouter"
  | "openai"
  | "anthropic"
  | "gemini"
  | "cerebras"
  | "ollama"
  | "openai_compatible";

export type RerankerProviderName =
  | "onnx"
  | "cohere"
  | "jina"
  | "lexical"
  | "none"
  | "flashrank";

export type ApiKeyProviderName =
  | "openai"
  | "anthropic"
  | "gemini"
  | "openrouter"
  | "cerebras"
  | "cohere"
  | "jina"
  | "openai_compatible";

export type AISettingsResponse = {
  scope: "personal" | "workspace";
  workspace_id: string | null;
  can_manage: boolean;

  llm_provider: string | null;
  llm_model: string | null;
  llm_base_url: string | null;

  embedding_provider: string | null;
  embedding_model: string | null;
  embedding_dimensions: number | null;

  reranker_provider: string | null;
  reranker_model: string | null;

  default_verification_mode: VerificationMode;
  retrieval_top_k: number | null;

  effective_llm_provider: string;
  effective_llm_model: string;
  effective_embedding_provider: string;
  effective_embedding_model: string;
  effective_embedding_dimensions: number;
  effective_reranker_provider: string;
  effective_reranker_model: string;
  effective_retrieval_top_k: number;

  configured_keys: Record<string, boolean>;
  env_keys: Record<string, boolean>;
  updated_at: string | null;
};

export type AISettingsUpdatePayload = {
  llm_provider?: string | null;
  llm_model?: string | null;
  llm_base_url?: string | null;
  embedding_provider?: string | null;
  embedding_model?: string | null;
  embedding_dimensions?: number | null;
  reranker_provider?: string | null;
  reranker_model?: string | null;
  default_verification_mode?: VerificationMode;
  retrieval_top_k?: number | null;
  api_keys?: Record<string, string>;
};
