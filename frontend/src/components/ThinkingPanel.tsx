import { useEffect, useState } from "react";

import type { ExecutionEvent, ThinkingStep } from "@/types/chat";

type ThinkingPanelProps = {
  steps: ThinkingStep[];
  events?: ExecutionEvent[];
  isStreaming?: boolean;
};

function formatStatus(status: ThinkingStep["status"]) {
  if (status === "completed") return "Done";
  if (status === "failed") return "Failed";
  if (status === "skipped") return "Skipped";
  return "In progress";
}

export function ThinkingPanel({
  steps,
  events,
  isStreaming = false,
}: ThinkingPanelProps) {
  const [open, setOpen] = useState(isStreaming);

  useEffect(() => {
    if (isStreaming) {
      setOpen(true);
    }
  }, [isStreaming]);

  const timeline: ExecutionEvent[] =
    events && events.length > 0
      ? events
      : steps.map((step) => ({ kind: "thinking", step }));

  if (!timeline.length) {
    return null;
  }

  const label = isStreaming
    ? "Working through steps"
    : `${timeline.length} step${timeline.length === 1 ? "" : "s"}`;

  return (
    <section className="thinking-panel" aria-label="Execution timeline">
      <button
        type="button"
        className={open ? "thinking-toggle is-open" : "thinking-toggle"}
        onClick={() => setOpen((value) => !value)}
        aria-expanded={open}
      >
        <span>Activity</span>
        <small className="thinking-count">{label}</small>
      </button>
      {open ? (
        <ol className="thinking-timeline">
          {timeline.map((event, index) => {
            if (event.kind === "thinking") {
              const { step } = event;
              return (
                <li
                  key={step.step_id}
                  className={`timeline-entry is-${step.status}`}
                >
                  <div className="timeline-entry-head">
                    <strong>{step.label}</strong>
                    <span className="timeline-status">
                      {formatStatus(step.status)}
                    </span>
                  </div>
                  {step.detail ? (
                    <p className="timeline-detail">{step.detail}</p>
                  ) : null}
                  {step.provider || step.model ? (
                    <small className="timeline-meta">
                      {[step.provider, step.model].filter(Boolean).join(" / ")}
                    </small>
                  ) : null}
                </li>
              );
            }

            if (event.kind === "tool_call") {
              return (
                <li
                  key={`tool-call-${event.id}-${index}`}
                  className="timeline-entry is-started"
                >
                  <div className="timeline-entry-head">
                    <strong>Tool call: {event.name}</strong>
                    <span className="timeline-status">Requested</span>
                  </div>
                  {event.arguments ? (
                    <p className="timeline-detail">
                      {typeof event.arguments === "string"
                        ? event.arguments
                        : JSON.stringify(event.arguments)}
                    </p>
                  ) : null}
                </li>
              );
            }

            if (event.kind === "tool_result") {
              return (
                <li
                  key={`tool-result-${event.id}-${index}`}
                  className={`timeline-entry is-${event.status === "ok" ? "completed" : "failed"}`}
                >
                  <div className="timeline-entry-head">
                    <strong>Tool result: {event.name}</strong>
                    <span className="timeline-status">
                      {event.status === "ok" ? "Done" : "Failed"}
                    </span>
                  </div>
                  <p className="timeline-detail">{event.summary}</p>
                </li>
              );
            }

            return (
              <li
                key={`handoff-${event.id}-${index}`}
                className="timeline-entry is-started"
              >
                <div className="timeline-entry-head">
                  <strong>Agent handoff: {event.agent_name}</strong>
                  <span className="timeline-status">{event.status}</span>
                </div>
                <p className="timeline-detail">{event.detail}</p>
              </li>
            );
          })}
        </ol>
      ) : null}
    </section>
  );
}
