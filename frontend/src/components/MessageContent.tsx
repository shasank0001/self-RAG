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

const CODE_TOKEN_RE =
  /(\/\/[^\n]*|#[^\n]*|\/\*[\s\S]*?\*\/|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`|\b(?:async|await|break|case|catch|class|const|continue|def|default|elif|else|enum|export|extends|false|finally|fn|for|from|func|function|if|impl|import|in|interface|let|match|new|None|null|pass|pub|raise|return|SELECT|FROM|WHERE|JOIN|INSERT|UPDATE|DELETE|CREATE|TABLE|struct|switch|throw|true|True|False|try|type|typeof|undefined|var|while|with|yield)\b|\b\d+(?:\.\d+)?\b)/g;

function highlightCode(source: string): ReactNode[] {
  const out: ReactNode[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;
  let keyIdx = 0;
  CODE_TOKEN_RE.lastIndex = 0;
  while ((match = CODE_TOKEN_RE.exec(source)) !== null) {
    if (match.index > lastIndex) {
      out.push(source.slice(lastIndex, match.index));
    }
    const token = match[0];
    let cls = "tok-keyword";
    if (token.startsWith("//") || token.startsWith("#") || token.startsWith("/*")) {
      cls = "tok-comment";
    } else if (token.startsWith('"') || token.startsWith("'") || token.startsWith("`")) {
      cls = "tok-string";
    } else if (/^\d/.test(token)) {
      cls = "tok-number";
    }
    out.push(
      <span key={`tok-${keyIdx++}`} className={cls}>
        {token}
      </span>,
    );
    lastIndex = CODE_TOKEN_RE.lastIndex;
  }
  if (lastIndex < source.length) {
    out.push(source.slice(lastIndex));
  }
  return out;
}

function extractLanguageFromPre(children: ReactNode): string | null {
  if (isValidElement<{ className?: string }>(children)) {
    const cls = children.props.className || "";
    const m = /language-([a-zA-Z0-9_+-]+)/.exec(cls);
    if (m) return m[1];
  }
  return null;
}

function CodeBlockPre({ children, ...props }: React.ComponentPropsWithoutRef<"pre">) {
  const [copied, setCopied] = useState(false);
  const language = extractLanguageFromPre(children);
  const rawCode = extractPlainText(children).replace(/\n$/, "");

  const onCopy = () => {
    if (!rawCode || !navigator.clipboard?.writeText) return;
    void navigator.clipboard.writeText(rawCode).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1800);
    });
  };

  return (
    <div className="code-block-wrap">
      <div className="code-block-toolbar">
        {language ? <span className="code-lang-badge">{language}</span> : <span />}
        <button
          type="button"
          className="code-copy-button"
          onClick={onCopy}
          aria-label="Copy code block"
        >
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
      <pre {...props}>
        <code className={language ? `language-${language}` : undefined}>
          {highlightCode(rawCode)}
        </code>
      </pre>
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
