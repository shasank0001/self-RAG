import { getToken } from "@/lib/auth/token";
import { getApiBaseUrl } from "@/lib/config";

export type ApiClientOptions = {
  method?: string;
  body?: unknown;
  headers?: Record<string, string>;
  signal?: AbortSignal;
};

export type StreamPostOptions = {
  signal?: AbortSignal;
  headers?: Record<string, string>;
};

export type ApiUploadOptions = {
  signal?: AbortSignal;
  headers?: Record<string, string>;
};

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: Record<string, unknown>;

  constructor(
    message: string,
    options: { status: number; code?: string; details?: Record<string, unknown> },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = options.status;
    this.code = options.code ?? "request_failed";
    this.details = options.details;
  }
}

export { getApiBaseUrl };
export const API_BASE_URL = getApiBaseUrl();

let selectedWorkspaceId: string | null = null;
let scopeController = new AbortController();
export function setApiWorkspace(id: string | null): void {
  scopeController.abort();
  scopeController = new AbortController();
  selectedWorkspaceId = id;
}

function captureScope(signal?: AbortSignal): { signal: AbortSignal; headers: Record<string, string> } {
  return {
    signal: signal ? AbortSignal.any([scopeController.signal, signal]) : scopeController.signal,
    headers: selectedWorkspaceId ? { "X-Workspace-ID": selectedWorkspaceId } : {},
  };
}

async function responseError(response: Response): Promise<ApiError> {
  try {
    const body = (await response.json()) as {
      error?: { message?: string; code?: string; details?: Record<string, unknown> };
    };
    return new ApiError(body.error?.message ?? `Request failed (${response.status})`, {
      status: response.status,
      code: body.error?.code,
      details: body.error?.details,
    });
  } catch {
    return new ApiError(`Request failed (${response.status}). Please try again.`, {
      status: response.status,
    });
  }
}

export async function apiDownload(path: string, filename: string): Promise<void> {
  const scope = captureScope();
  const token = await getToken();
  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    headers: {
      ...scope.headers,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    signal: scope.signal,
  });
  if (!response.ok) throw await responseError(response);
  const blob = await response.blob();
  if (scope.signal.aborted) return;
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function apiFetch<T>(path: string, options: ApiClientOptions = {}): Promise<T> {
  const { method = "GET", body, headers = {}, signal } = options;
  const scope = captureScope(signal);
  const token = await getToken();

  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method,
    headers: {
      "Content-Type": "application/json",
      ...scope.headers,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...headers,
    },
    body: body ? JSON.stringify(body) : undefined,
    signal: scope.signal,
  });

  if (!response.ok) {
    throw await responseError(response);
  }

  if (response.status === 204 || response.status === 205) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

export async function streamPost(
  path: string,
  payload: unknown,
  options: StreamPostOptions = {},
): Promise<ReadableStream<Uint8Array> | null> {
  const { signal, headers = {} } = options;
  const scope = captureScope(signal);
  const token = await getToken();

  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      ...scope.headers,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...headers,
    },
    body: JSON.stringify(payload),
    signal: scope.signal,
  });

  if (!response.ok) {
    throw await responseError(response);
  }

  return response.body;
}

export async function apiUpload<T>(
  path: string,
  body: FormData,
  options: ApiUploadOptions = {},
): Promise<T> {
  const { signal, headers = {} } = options;
  const scope = captureScope(signal);
  const token = await getToken();

  const response = await fetch(`${getApiBaseUrl()}${path}`, {
    method: "POST",
    headers: {
      ...scope.headers,
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
      ...headers,
    },
    body,
    signal: scope.signal,
  });

  if (!response.ok) {
    throw await responseError(response);
  }

  return (await response.json()) as T;
}
