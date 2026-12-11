/// <reference types="vite/client" />

interface SelfRagRuntimeConfig {
  API_BASE_URL?: string;
  AUTH_PROVIDER?: string;
  CLERK_PUBLISHABLE_KEY?: string;
  BYPASS_AUTH?: string;
}

interface Window {
  __SELF_RAG_CONFIG__?: SelfRagRuntimeConfig;
}

interface ImportMetaEnv {
  readonly VITE_API_BASE_URL?: string;
  readonly VITE_AUTH_PROVIDER?: string;
  readonly VITE_CLERK_PUBLISHABLE_KEY?: string;
  readonly VITE_BYPASS_AUTH?: string;
  readonly VITE_MOCK_API?: string;
  readonly CHAT_STREAM_RETRY_MAX_ATTEMPTS?: string;
  readonly CHAT_STREAM_RETRY_BASE_MS?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
