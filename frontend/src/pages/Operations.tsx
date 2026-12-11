import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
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
import { api, when } from "../services/api";
import type { Scan } from "../types";
import { ScanButton } from "./Monitoring";
export function Terminal() {
  const { data, base, refresh } = useWorkspace(),
    [lines, L] = useState([
      "ASA project console ready. Type help for available commands.",
    ]),
    [cmd, C] = useState(""),
    [commands, H] = useState<string[]>([]),
    [pos, P] = useState(0),
    task = useTask();
  async function execute() {
    const input = cmd.trim();
    if (!input) return;
    C("");
    H([...commands, input]);
    P(commands.length + 1);
    if (input === "clear") {
      L([]);
      return;
    }
    L((v) => [...v, "asa › " + input]);
    let out = "";
    switch (input) {
      case "help":
        out =
          "status   Project and model configuration\nfiles    List snapshot files\nscan     Run defensive source checks\nhistory  Show stored scan runs\nevents   Show recent events\nclear    Clear output";
        break;
      case "status":
        out =
          data.project.name +
          " · " +
          data.files.length +
          " source files · AI provider: " +
          data.project.config.provider;
        break;
      case "files":
        out = data.files.join("\n") || "No files.";
        break;
      case "scan": {
        const r = await api<{ id: number }>(base + "/scan", {});
        await refresh();
        out = "Completed scan #" + r.id;
        break;
      }
      case "history":
        out =
          data.history
            .map(
              (r) =>
                "#" + r.id + "  " + when(r.time) + "  " + r.count + " findings",
            )
            .join("\n") || "No scans yet.";
        break;
      case "events": {
        const e = await api<{ time: string; category: string }[]>(
          base + "/events",
        );
        out =
          e
            .slice(0, 15)
            .map((v) => v.time + "  " + v.category)
            .join("\n") || "No events yet.";
        break;
      }
      default:
        out = "Unknown command. Type help.";
    }
    L((v) => [...v, out]);
  }
  return (
    <>
      <Heading
        title="Terminal"
        sub="Project commands operate on the stored workspace."
      />
      <Panel
        title="Project console"
        action={<Badge>Restricted commands</Badge>}
      >
        <div className="console" role="log">
          {lines.map((l, i) => (
            <pre key={i}>{l}</pre>
          ))}
        </div>
        <form
          className="command"
          onSubmit={(e) => {
            e.preventDefault();
            void task.act(execute);
          }}
        >
          <b>asa ›</b>
          <input
            autoComplete="off"
            aria-label="Command"
            value={cmd}
            onChange={(e) => C(e.target.value)}
            onKeyDown={(e) => {
              if (["ArrowUp", "ArrowDown"].includes(e.key)) {
                e.preventDefault();
                const i = Math.max(
                  0,
                  Math.min(
                    commands.length,
                    pos + (e.key === "ArrowUp" ? -1 : 1),
                  ),
                );
                P(i);
                C(commands[i] || "");
              }
            }}
          />
          <button disabled={task.busy}>Run</button>
          <button type="button" onClick={() => L([])}>
            Clear
          </button>
        </form>
        <Notice value={task.error} />
      </Panel>
    </>
  );
}
export function History() {
  const { data, base } = useWorkspace(),
    [params] = useSearchParams(),
    [q, Q] = useState(""),
    [filter, F] = useState("All"),
    [sort, S] = useState("Newest"),
    [detail, D] = useState<Scan | null>(null),
    task = useTask();
  async function open(id: number) {
    D(await api<Scan>(base + "/scans/" + id));
  }
  const selected = params.get("scan");
  useEffect(() => {
    if (selected) void task.act(() => open(Number(selected)));
    else D(null);
  }, [selected, base]);
  const records = data.history
    .filter(
      (r) =>
        ("#" + r.id + " " + data.project.name + " " + when(r.time))
          .toLowerCase()
          .includes(q.toLowerCase()) &&
        (filter === "All" ||
          (filter === "Has findings" ? r.count > 0 : r.count === 0)),
    )
    .sort((a, b) =>
      sort === "Newest"
        ? b.id - a.id
        : sort === "Oldest"
          ? a.id - b.id
          : b.count - a.count,
    );
  return (
    <>
      <Heading
        title="Scan History"
        sub="Completed source checks and their recorded evidence."
        action={<ScanButton />}
      />
      <div className="toolbar">
        <input
          aria-label="Search scans"
          placeholder="Search ID, project or date"
          value={q}
          onChange={(e) => Q(e.target.value)}
        />
        <select
          aria-label="Results"
          value={filter}
          onChange={(e) => F(e.target.value)}
        >
          {["All", "Has findings", "Clear"].map((v) => (
            <option key={v}>{v}</option>
          ))}
        </select>
        <select
          aria-label="Sort scans"
          value={sort}
          onChange={(e) => S(e.target.value)}
        >
          {["Newest", "Oldest", "Most findings"].map((v) => (
            <option key={v}>{v}</option>
          ))}
        </select>
      </div>
      <Notice value={task.error} />
      <Panel title="Scan runs" action={<Badge>{records.length} runs</Badge>}>
        {records.length ? (
          <div className="scroll">
            <table>
              <thead>
                <tr>
                  {[
                    "Scan ID",
                    "Project",
                    "Date",
                    "Duration",
                    "Findings",
                    "Score",
                    "Status",
                  ].map((v) => (
                    <th key={v}>{v}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {records.map((r) => (
                  <tr key={r.id}>
                    <td>
                      <button
                        className="link"
                        onClick={() => task.act(() => open(r.id))}
                      >
                        SCN-{r.id}
                      </button>
                    </td>
                    <td>{data.project.name}</td>
                    <td>{when(r.time)}</td>
                    <td>{r.duration} ms</td>
                    <td>{r.count}</td>
                    <td>{r.score}</td>
                    <td>
                      <Badge tone="low">Completed</Badge>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty title="No matching scans" />
        )}
      </Panel>
      {detail && (
        <Dialog title={"Scan #" + detail.id} close={() => D(null)}>
          <p>
            {when(detail.time)} · {detail.duration} ms · Score {detail.score}
          </p>
          {detail.findings.map((f) => (
            <div className="dist" key={f.id}>
              <Badge tone={f.severity}>{f.severity}</Badge> {f.title}
              <small>
                {f.path}:{f.line}
              </small>
            </div>
          ))}
          {!detail.findings.length && <p>No configured rules matched.</p>}
        </Dialog>
      )}
    </>
  );
}
