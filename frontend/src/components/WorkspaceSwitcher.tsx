import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace, type Workspace } from "@/lib/workspace/context";

export function WorkspaceSwitcher() {
  const { workspace, preferredWorkspaceId, selectWorkspace } = useWorkspace();
  const navigate = useNavigate();
  const query = useQuery({
    queryKey: ["workspaces"],
    queryFn: () => apiFetch<Workspace[]>("/api/v1/workspaces"),
  });

  useEffect(() => {
    if (!query.data) return;

    // Re-hydrate persisted workspace after full-page reloads (e.g., OAuth callbacks)
    // using the server's authoritative membership list.
    if (!workspace && preferredWorkspaceId) {
      const restored = query.data.find((item) => item.id === preferredWorkspaceId);
      if (restored) {
        selectWorkspace(restored);
      } else {
        selectWorkspace(null);
      }
      return;
    }

    if (!workspace) return;
    const current = query.data.find((item) => item.id === workspace.id);
    if (!current || current.role !== workspace.role) {
      selectWorkspace(current ?? null);
      navigate("/");
    } else if (current.name !== workspace.name) {
      // Name-only updates refresh header metadata without kicking the user off their current page.
      selectWorkspace(current);
    }
  }, [query.data, workspace, preferredWorkspaceId, selectWorkspace, navigate]);

  return (
    <div className="workspace-switcher">
      <label htmlFor="workspace-picker">Workspace</label>
      <select
        id="workspace-picker"
        value={workspace?.id ?? ""}
        onChange={(event) => {
          selectWorkspace(
            query.data?.find((item) => item.id === event.target.value) ?? null,
          );
          navigate("/");
        }}
      >
        <option value="">Personal</option>
        {query.data?.map((item) => (
          <option key={item.id} value={item.id}>
            {item.name}
          </option>
        ))}
      </select>
      {query.error ? (
        <span className="bins-inline-error" role="status">
          Could not load companies
        </span>
      ) : null}
    </div>
  );
}
