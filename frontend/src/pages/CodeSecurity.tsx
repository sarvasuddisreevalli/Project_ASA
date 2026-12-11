import { SourceControl } from "../components/SourceControl";
import { useEffect, useRef, useState } from "react";
import { diffLines } from "diff";
import { Link } from "react-router-dom";
import { Code2, Sparkles } from "lucide-react";
import {
  Badge,
  Dialog,
  Empty,
  Heading,
  Notice,
  Panel,
  useTask,
} from "../components/UI";
import { useWorkspace } from "../context/WorkspaceContext";
import { api, keyStore } from "../services/api";
import type { Proposal, Source } from "../types";
import { ScanButton } from "./Monitoring";
export default function CodeSecurity() {
  const { data, base, refresh, notify } = useWorkspace(),
    task = useTask();
  const [severity, S] = useState("All"),
    [q, Q] = useState(""),
    [id, I] = useState(""),
    [source, F] = useState<Source | null>(null),
    [proposal, P] = useState<Proposal | null>(null),
    [consent, C] = useState(false);
  const highlightRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (source) {
      highlightRef.current?.scrollIntoView({ block: "center" });
    }
  }, [source]);
  const findings = (data.scan?.findings || []).filter(
      (f) =>
        (severity === "All" || severity === f.severity) &&
        (f.title + " " + f.path).toLowerCase().includes(q.toLowerCase()),
    ),
    f = findings.find((v) => v.id === id) || findings[0];
  return (
    <>
      <Heading
        title="Code Security"
        sub="Review findings in the stored project snapshot."
        action={<ScanButton />}
      />
      <div className="toolbar">
        <input
          placeholder="Search findings or files"
          aria-label="Search findings"
          value={q}
          onChange={(e) => Q(e.target.value)}
        />
        <select
          aria-label="Filter severity"
          value={severity}
          onChange={(e) => S(e.target.value)}
        >
          {["All", "Critical", "High", "Medium", "Low"].map((s) => (
            <option key={s}>{s}</option>
          ))}
        </select>
        <SourceControl />
        <Link to={base + "/terminal"}>Open terminal ↗</Link>
      </div>
      <Notice value={task.error} />
      <div className="split">
        <Panel title="Findings" action={<Badge>{findings.length}</Badge>}>
          {findings.map((v) => (
            <button
              className={"listitem " + (v.id === f?.id ? "active" : "")}
              key={v.id}
              onClick={() => I(v.id)}
            >
              <div>
                <strong>{v.title}</strong>
                <small>
                  {v.path}:{v.line}
                </small>
              </div>
              <Badge tone={v.severity}>{v.severity}</Badge>
            </button>
          ))}
          {!findings.length && (
            <Empty
              title={
                data.scan ? "No matching findings" : "Ready for first scan"
              }
            />
          )}
        </Panel>
        <Panel title="Evidence & remediation">
          {f ? (
            <>
              <Badge tone={f.severity}>{f.severity}</Badge>
              <h2>{f.title}</h2>
              <p>
                {f.category} · {f.path}:{f.line}
              </p>
              <pre>
                {f.line} {f.evidence}
              </pre>
              <h3>Why this was flagged</h3>
              <p>
                The scanner matched a {f.category.toLowerCase()} review rule on
                this line. Inspect the surrounding code to confirm whether the
                risk applies.
              </p>
              <h3>Recommended correction</h3>
              <p>{f.solution}</p>
              <div className="toolbar">
                <button
                  disabled={task.busy}
                  onClick={() =>
                    task.act(async () =>
                      F(
                        await api<Source>(
                          base + "/file?path=" + encodeURIComponent(f.path),
                        ),
                      ),
                    )
                  }
                >
                  <Code2 />
                  View error
                </button>
                <button
                  className="primary"
                  onClick={() => {
                    task.clear();
                    C(true);
                  }}
                >
                  <Sparkles />
                  AI auto fix
                </button>
              </div>
            </>
          ) : (
            <Empty title="Select a finding" />
          )}
        </Panel>
      </div>
      {source && (
        <Dialog title={source.path} close={() => F(null)}>
          <pre className="source">
            {source.body.split(/\r?\n/).map((s, i) => {
              const hit = i + 1 === f?.line;
              return (
                <div
                  key={i}
                  ref={hit ? highlightRef : undefined}
                  className={hit ? "highlight" : ""}
                >
                  <em>{i + 1}</em>
                  {s || " "}
                </div>
              );
            })}
          </pre>
        </Dialog>
      )}
      {consent && (
        <Dialog
          title="Request a proposed fix"
          close={() => {
            C(false);
            task.clear();
          }}
        >
          <p>
            Send this finding and its source file to{" "}
            <b>
              {data.project.config.provider} / {data.project.config.model}
            </b>
            . Review the proposed diff before changing the stored snapshot.
          </p>
          <Notice value={task.error} />
          <button
            disabled={task.busy || !f}
            className="primary"
            onClick={() =>
              task.act(async () => {
                if (!f) return;
                const v = await api<Proposal>(base + "/propose", {
                  finding: f.id,
                  apiKey: keyStore.get(data.project.id),
                });
                P(v);
                C(false);
              })
            }
          >
            {task.busy ? "Waiting for model…" : "Generate proposal"}
          </button>
        </Dialog>
      )}
      {proposal && (
        <Dialog
          title="Review proposed fix"
          close={() => {
            P(null);
            task.clear();
          }}
        >
          <Badge>{proposal.path}</Badge>
          <p>{proposal.explanation}</p>
          <pre className="diff">
            {diffLines(proposal.original, proposal.updated).map((part, i) => (
              <span
                key={i}
                className={part.added ? "add" : part.removed ? "remove" : ""}
              >
                {part.value
                  .split(/(?<=\n)/)
                  .map(
                    (l) => (part.added ? "+ " : part.removed ? "- " : "  ") + l,
                  )
                  .join("")}
              </span>
            ))}
          </pre>
          <p>
            Rescan: approval updates the ASA snapshot and runs a new source
            scan. Project tests: not run. Your local files and GitHub
            repository stay under your control.
          </p>
          <Notice value={task.error} />
          <button
            className="primary"
            disabled={task.busy}
            onClick={() =>
              task.act(async () => {
                await api(base + "/apply", { proposal: proposal.id });
                P(null);
                await refresh();
                notify("Snapshot updated and rescanned.");
              })
            }
          >
            Approve & rescan
          </button>
        </Dialog>
      )}
    </>
  );
}
