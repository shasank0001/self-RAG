import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiFetch, apiUpload } from "@/lib/api/client";
import { mockBins } from "@/lib/mocks/chatFixtures";
import type { BinRecord, IngestionAcceptedResponse } from "@/types/chat";

const mockMode = import.meta.env.VITE_MOCK_API === "true";

export function useBins(options?: {
  search: string;
  visibility: string;
  offset: number;
}) {
  const params = new URLSearchParams({
    limit: options ? "50" : "500",
    offset: String(options?.offset ?? 0),
  });
  if (options?.search) params.set("q", options.search);
  if (options?.visibility && options.visibility !== "all") {
    params.set("visibility", options.visibility);
  }

  return useQuery({
    queryKey: options && !mockMode ? ["bins", options] : ["bins"],
    queryFn: mockMode
      ? async () => mockBins
      : () => apiFetch<BinRecord[]>(`/api/v1/bins?${params}`),
  });
}

export function useCreateBin() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (payload: {
      title: string;
      description?: string | null;
      visibility?: "private" | "workspace" | "restricted";
      contextual_retrieval_enabled?: boolean;
    }) =>
      apiFetch<BinRecord>("/api/v1/bins", {
        method: "POST",
        body: {
          title: payload.title,
          description: payload.description || null,
          visibility: payload.visibility ?? "private",
          contextual_retrieval_enabled: Boolean(
            payload.contextual_retrieval_enabled,
          ),
        },
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["bins"] });
    },
  });
}

export function useUploadBinFile() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ binId, file }: { binId: string; file: File }) => {
      const formData = new FormData();
      formData.append("file", file);
      return apiUpload<IngestionAcceptedResponse>(
        `/api/v1/bins/${binId}/items/upload`,
        formData,
      );
    },
    onSuccess: (result) =>
      client.invalidateQueries({ queryKey: ["documents", result.bin_id] }),
  });
}

export function useUpdateBin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      binId,
      title,
      description,
      contextual_retrieval_enabled,
    }: {
      binId: string;
      title?: string;
      description?: string | null;
      contextual_retrieval_enabled?: boolean;
    }) =>
      apiFetch<BinRecord>(`/api/v1/bins/${binId}`, {
        method: "PATCH",
        body: {
          ...(title !== undefined ? { title } : {}),
          ...(description !== undefined ? { description } : {}),
          ...(contextual_retrieval_enabled !== undefined
            ? { contextual_retrieval_enabled }
            : {}),
        },
      }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["bins"] });
    },
  });
}

export function useDeleteBin() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (binId: string) =>
      apiFetch<void>(`/api/v1/bins/${binId}`, { method: "DELETE" }),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["bins"] });
    },
  });
}

export function useIngestBinText() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: ({
      binId,
      text,
      sourceName,
    }: {
      binId: string;
      text: string;
      sourceName?: string;
    }) =>
      apiFetch<IngestionAcceptedResponse>(`/api/v1/bins/${binId}/items/text`, {
        method: "POST",
        body: {
          text,
          ...(sourceName?.trim() ? { source_name: sourceName.trim() } : {}),
        },
      }),
    onSuccess: (result) =>
      client.invalidateQueries({ queryKey: ["documents", result.bin_id] }),
  });
}
