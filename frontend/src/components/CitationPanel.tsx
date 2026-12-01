import type { Citation } from "@/types/chat";

type CitationPanelProps = {
  citations: Citation[];
  onInspectCitation?: (citation: Citation) => void;
};

export function CitationPanel({
  citations,
  onInspectCitation,
}: CitationPanelProps) {
  if (!citations.length) {
    return null;
  }

  return (
    <section className="citation-panel">
      <h4>Sources</h4>
      <div className="citation-list">
        {citations.map((citation) => {
          const canInspect = Boolean(
            onInspectCitation && citation.bin_id && citation.item_id,
          );
          return (
            <article
              key={`${citation.chunk_id}-${citation.item_name}`}
              className="citation-item"
            >
              <div className="citation-item-header">
                <p className="citation-meta">
                  {citation.bin_title} · {citation.item_name}
                  {citation.version ? ` · v${citation.version}` : ""}
                </p>
                {canInspect ? (
                  <button
                    type="button"
                    className="citation-inspect-button"
                    onClick={() => onInspectCitation?.(citation)}
                  >
                    Inspect source
                  </button>
                ) : null}
              </div>
              <p className="citation-excerpt">{citation.chunk_excerpt}</p>
            </article>
          );
        })}
      </div>
    </section>
  );
}
