import { useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import { useNavigate } from "react-router-dom";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace, type Workspace } from "@/lib/workspace/context";

export function WorkspaceSwitcher() {
  const { workspace, selectWorkspace } = useWorkspace();
  const navigate = useNavigate();
  const query = useQuery({
    queryKey: ["workspaces"],
    queryFn: () => apiFetch<Workspace[]>("/api/v1/workspaces"),
  });
  useEffect(() => {
    if (!workspace || !query.data) return;
    const current = query.data.find((item) => item.id === workspace.id);
    if (
      !current ||
      current.role !== workspace.role ||
      current.name !== workspace.name
    ) {
      selectWorkspace(current ?? null);
      navigate("/");
    }
  }, [query.data, workspace, selectWorkspace, navigate]);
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
