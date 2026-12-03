import { useMutation, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { apiFetch } from "@/lib/api/client";
import { useWorkspace, type Workspace } from "@/lib/workspace/context";

export function InvitePage() {
  const [token] = useState(
    () => new URLSearchParams(window.location.hash.slice(1)).get("token") ?? "",
  );
  const { selectWorkspace } = useWorkspace();
  const navigate = useNavigate();
  useEffect(() => {
    window.history.replaceState(
      window.history.state,
      "",
      window.location.pathname,
    );
  }, []);
  const invitation = useQuery({
    queryKey: ["invite", token],
    enabled: !!token,
    retry: false,
    queryFn: () =>
      apiFetch<{ name: string; role: string }>(
        "/api/v1/workspaces/invitations/inspect",
        { method: "POST", body: { token } },
      ),
  });
  const accept = useMutation({
    mutationFn: () =>
      apiFetch<Workspace>("/api/v1/workspaces/invitations/accept", {
        method: "POST",
        body: { token },
      }),
    onSuccess: (workspace) => {
      selectWorkspace(workspace);
      navigate("/", { replace: true });
    },
  });
  return (
    <section className="page-card company-page">
      <span className="bin-step-kicker">Company invitation</span>
      <h2>Join your colleagues</h2>
      {!token ? (
        <p>
          This invitation link is incomplete. Open the original link from your
          administrator.
        </p>
      ) : invitation.isLoading ? (
        <p>Checking invitation and verified email…</p>
      ) : null}
      {invitation.data ? (
        <>
          <p>
            You’ve been invited to <strong>{invitation.data.name}</strong> as{" "}
            {/^[aeiou]/i.test(invitation.data.role) ? "an" : "a"}{" "}
            <strong>{invitation.data.role}</strong>.
          </p>
          <p>
            Your personal bins stay private. Company sharing follows workspace
            and bin permissions.
          </p>
          <button
            className="bins-primary-button"
            disabled={accept.isPending}
            onClick={() => accept.mutate()}
          >
            {accept.isPending ? "Joining…" : "Accept invitation"}
          </button>
        </>
      ) : null}
      {invitation.error || accept.error ? (
        <p className="bins-inline-error" role="alert">
          {(invitation.error ?? accept.error)?.message}
        </p>
      ) : null}
      <p>
        <Link to="/">Return to bins</Link>
      </p>
    </section>
  );
}
