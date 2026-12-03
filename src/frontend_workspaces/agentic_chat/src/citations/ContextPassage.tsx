import React, { useEffect, useState } from "react";

const english = {
  open: "Read passage",
  link: "Open in Enrooted Context",
  loading: "Loading passage…",
  unavailable: "This passage is unavailable.",
  expired: "This citation has expired.",
  error: "Could not load the passage.",
  retry: "Try again",
  signIn: "Sign in again to open this passage.",
  context: "Additional context",
  cited: "Cited passage",
  version: "Version",
  hit: "Search hit",
  contextOrigin: "Search context",
  expansion: "Expansion",
  reading: "Reading",
};
export type PassageLabels = typeof english;

export interface ContextSource {
  n: number;
  thread_id?: string;
  turn_id?: string;
  agent_id?: string;
  version?: number;
  pages?: number[];
  origin?: "hit" | "context" | "expansion" | "reading";
  origins?: Array<"hit" | "context" | "expansion" | "reading">;
  inclusion_reason?: string;
}

type OpenResult = {
  status: "ok" | "expired" | "unavailable" | "signIn" | "error";
  document_url?: string;
  text?: string;
  cited?: { start: number; end: number };
};

/** Mounted for a single source. Unmounting discards even a successful authorized read. */
export function ContextPassage({
  source,
  initialOpen,
  labels = english,
}: {
  source: ContextSource;
  initialOpen: boolean;
  labels?: PassageLabels;
}): React.ReactElement {
  const [attempt, setAttempt] = useState(initialOpen ? 1 : 0);
  const [result, setResult] = useState<OpenResult | null>(null);
  const { thread_id, turn_id, n, agent_id, origin } = source;
  useEffect(() => {
    if (!attempt || !thread_id || !turn_id || !agent_id) return;
    const controller = new AbortController();
    const url =
      "/api/context-citations/" +
      [thread_id, turn_id, String(n)].map(encodeURIComponent).join("/") +
      "?" +
      new URLSearchParams({ agent_id });
    async function read() {
      try {
        const response = await fetch(url, {
          method: "POST",
          credentials: "same-origin",
          cache: "no-store",
          signal: controller.signal,
        });
        const value = response.ok
          ? await response.json()
          : { status: response.status === 401 ? "signIn" : "error" };
        if (!controller.signal.aborted) setResult(value);
      } catch {
        if (!controller.signal.aborted) setResult({ status: "error" });
      }
    }
    void read();
    return () => controller.abort();
  }, [attempt, thread_id, turn_id, n, agent_id]);

  const chars = Array.from(result?.text ?? "");
  const range = result?.status === "ok" ? result.cited : undefined;
  const before = range && chars.slice(0, range.start).join("");
  const after = range && chars.slice(range.end).join("");
  const link = result?.document_url;
  return (
    <div className="cuga-context-passage">
      <small>
        {[
          source.version != null && labels.version + " " + source.version,
          ...(source.origins ?? (origin ? [origin] : [])).map(kind => labels[kind === "context" ? "contextOrigin" : kind]),
          source.inclusion_reason,
        ]
          .filter(Boolean)
          .join(" · ")}
      </small>
      <div role="status">
        {!!attempt && !result && labels.loading}
        {result && result.status !== "ok" && labels[result.status]}
      </div>
      {(!attempt || result?.status === "error") && (
        <button
          type="button"
          onClick={() => {
            setResult(null);
            setAttempt((value) => value + 1);
          }}
        >
          {attempt ? labels.retry : labels.open}
        </button>
      )}
      {range && (
        <blockquote
          style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
        >
          {before && (
            <div>
              <small>{labels.context}</small>
              <p>{before}</p>
            </div>
          )}
          <small>{labels.cited}</small>
          <p>
            <mark>{chars.slice(range.start, range.end).join("")}</mark>
          </p>
          {after && (
            <div>
              <small>{labels.context}</small>
              <p>{after}</p>
            </div>
          )}
        </blockquote>
      )}
      {(result?.status === "ok" || result?.status === "expired") &&
        link?.startsWith("https://") && (
          <a
            href={link}
            target="_blank"
            rel="noopener noreferrer"
            referrerPolicy="no-referrer"
          >
            {labels.link} ↗
          </a>
        )}
    </div>
  );
}
