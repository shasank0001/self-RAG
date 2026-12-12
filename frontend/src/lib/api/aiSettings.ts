import { apiFetch } from "@/lib/api/client";
import type {
  AISettingsResponse,
  AISettingsUpdatePayload,
} from "@/types/aiSettings";

export function fetchAISettings(): Promise<AISettingsResponse> {
  return apiFetch<AISettingsResponse>("/api/v1/settings/ai");
}

export function updateAISettings(
  payload: AISettingsUpdatePayload,
): Promise<AISettingsResponse> {
  return apiFetch<AISettingsResponse>("/api/v1/settings/ai", {
    method: "PUT",
    body: payload,
  });
}
