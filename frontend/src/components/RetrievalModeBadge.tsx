import type { RetrievalMode } from "@/types/chat";

type RetrievalModeBadgeProps = {
  mode: RetrievalMode | null;
  pending?: boolean;
};

export function RetrievalModeBadge({ mode, pending = false }: RetrievalModeBadgeProps) {
  if (pending && mode === null) {
    return <span className="retrieval-badge is-parametric">Retrieving…</span>;
  }
  const resolved = mode ?? "parametric";
  return (
    <span className={resolved === "grounded" ? "retrieval-badge is-grounded" : "retrieval-badge is-parametric"}>
      {resolved === "grounded" ? "Grounded" : "Parametric"}
    </span>
  );
}
