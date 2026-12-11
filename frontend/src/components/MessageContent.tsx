import { cloneElement, isValidElement, useState, type ReactNode } from "react";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

import type { Citation } from "@/types/chat";

type MessageContentProps = {
  content: string;
  citations?: Citation[];
  onInspectCitation?: (citation: Citation) => void;
};

const INLINE_CITATION_SPLIT_RE = /(\[\d+(?:\s*,\s*\d+)*\])/g;
const INLINE_CITATION_EXACT_RE = /^\[(\d+(?:\s*,\s*\d+)*)\]$/;

function extractPlainText(node: ReactNode): string {
  if (typeof node === "string" || typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(extractPlainText).join("");
  if (isValidElement<{ children?: ReactNode }>(node)) {
    return extractPlainText(node.props.children);
  }
  return "";
}

function findCitationForIndex(citations: Citation[], index: number): Citation | undefined {
  const hasExplicitIndices = citations.some((item) => typeof item.citation_index === "number");
  if (hasExplicitIndices) {
    return citations.find((item) => item.citation_index === index);
  }
  if (index >= 1 && index <= citations.length) {
    return citations[index - 1];
  }
  return undefined;
}

function renderInlineCitations(
  node: ReactNode,
  citations: Citation[],
  onInspectCitation?: (citation: Citation) => void,
  keyPrefix = "cit",
): ReactNode {
  if (!citations.length) {
    return node;
  }

  if (typeof node === "string") {
    if (!node.includes("[")) {
      return node;
    }
    const parts = node.split(INLINE_CITATION_SPLIT_RE);
    if (parts.length === 1) {
      return node;
    }
    return parts.map((part, idx) => {
      const match = INLINE_CITATION_EXACT_RE.exec(part);
      if (!match) {
        return part;
      }
      const numbers = match[1]
        .split(",")
        .map((tok) => Number(tok.trim()))
        .filter((num) => Number.isInteger(num) && num >= 1);
      const matchedPairs = numbers.map((num) => ({ num, citation: findCitationForIndex(citations, num) }));
      if (!matchedPairs.some((entry) => entry.citation !== undefined)) {
        return part;
      }
      return matchedPairs.map(({ num: citationNumber, citation: matched }, subIdx) => {
        if (!matched) {
          return `[${citationNumber}]`;
        }
        const tooltip = `${matched.bin_title} · ${matched.item_name}`;
        const canInspect = Boolean(onInspectCitation && matched.bin_id && matched.item_id);
        if (canInspect) {
          return (
            <sup key={`${keyPrefix}-${idx}-${subIdx}-${citationNumber}`} className="inline-citation-wrap">
              <button
                type="button"
                className="inline-citation"
                onClick={() => onInspectCitation?.(matched)}
                title={tooltip}
                aria-label={`Inspect citation ${citationNumber}: ${matched.item_name}`}
              >
                [{citationNumber}]
              </button>
            </sup>
          );
        }
        return (
          <sup key={`${keyPrefix}-${idx}-${subIdx}-${citationNumber}`} className="inline-citation-wrap">
            <span className="inline-citation is-static" title={tooltip}>
              [{citationNumber}]
            </span>
          </sup>
        );
      });
    });
  }

  if (Array.isArray(node)) {
    return node.map((child, idx) =>
      renderInlineCitations(child, citations, onInspectCitation, `${keyPrefix}-${idx}`),
    );
  }

  if (isValidElement<{ children?: ReactNode }>(node)) {
    if (
      node.type === "code" ||
      node.type === "pre" ||
      node.type === "a" ||
      typeof node.type !== "string"
    ) {
      return node;
    }
    if (node.props.children === undefined) {
      return node;
    }
    return cloneElement(node, {
      children: renderInlineCitations(
        node.props.children,
        citations,
        onInspectCitation,
        `${keyPrefix}-el`,
      ),
    });
  }

  return node;
}

function CodeBlockPre({ children, ...props }: React.ComponentPropsWithoutRef<"pre">) {
  const [copied, setCopied] = useState(false);

  const onCopy = () => {
    const text = extractPlainText(children).replace(/\n$/, "");
    if (!text || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    });
  };

  return (
    <div className="code-block-wrap">
      <button
        type="button"
        className="code-copy-button"
        onClick={onCopy}
        aria-label="Copy code block"
      >
        {copied ? "Copied" : "Copy"}
      </button>
      <pre {...props}>{children}</pre>
    </div>
  );
}

export function CopyTextButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);

  const onCopy = () => {
    if (!text || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(text).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    });
  };

  return (
    <button type="button" className="message-copy-button" onClick={onCopy}>
      {copied ? "Copied" : label}
    </button>
  );
}

export function MessageContent({
  content,
  citations = [],
  onInspectCitation,
}: MessageContentProps) {
  return (
    <div className="message-content">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        components={{
          a: ({ href, children, ...props }) => (
            <a
              href={href}
              target="_blank"
              rel="noreferrer noopener"
              {...props}
            >
              {children}
            </a>
          ),
          p: ({ children, ...props }) => (
            <p {...props}>{renderInlineCitations(children, citations, onInspectCitation, "p")}</p>
          ),
          li: ({ children, ...props }) => (
            <li {...props}>{renderInlineCitations(children, citations, onInspectCitation, "li")}</li>
          ),
          blockquote: ({ children, ...props }) => (
            <blockquote {...props}>
              {renderInlineCitations(children, citations, onInspectCitation, "bq")}
            </blockquote>
          ),
          td: ({ children, ...props }) => (
            <td {...props}>{renderInlineCitations(children, citations, onInspectCitation, "td")}</td>
          ),
          th: ({ children, ...props }) => (
            <th {...props}>{renderInlineCitations(children, citations, onInspectCitation, "th")}</th>
          ),
          pre: CodeBlockPre,
          table: ({ children, ...props }) => (
            <div className="message-table-scroll">
              <table {...props}>{children}</table>
            </div>
          ),
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}
