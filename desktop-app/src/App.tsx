import React, { useEffect, useRef, useState } from "react";
import { Channel, invoke } from "@tauri-apps/api/core";
import { getCurrentWebview } from "@tauri-apps/api/webview";
import { open } from "@tauri-apps/plugin-dialog";

interface ConversionSummary {
  mxl_path: string;
  plg_path: string;
  installed_plg_path: string;
  breaks_applied: number;
  overrides_applied: number;
  warnings: string[];
  opened_in_sibelius: boolean;
  open_target_description: string;
}

interface FileConversionOutcome {
  musx_path: string;
  ok: boolean;
  summary: ConversionSummary | null;
  error: string | null;
}

interface BatchConversionResult {
  results: FileConversionOutcome[];
}

type SidecarProgressEvent =
  | { kind: "batch_started"; total: number }
  | {
      kind: "file_queued";
      index: number;
      total: number;
      musx_path: string;
      file_name: string;
    }
  | {
      kind: "stage";
      index: number;
      total: number;
      musx_path: string;
      stage: string;
      payload: Record<string, unknown>;
    }
  | {
      kind: "log";
      index: number;
      total: number;
      musx_path: string;
      stream: string;
      line: string;
    }
  | {
      kind: "file_completed";
      index: number;
      total: number;
      musx_path: string;
      summary: ConversionSummary;
    }
  | {
      kind: "file_failed";
      index: number;
      total: number;
      musx_path: string;
      error: string;
    }
  | {
      kind: "batch_finished";
      total: number;
      succeeded: number;
      failed: number;
    };

type QueueItemStatus = "pending" | "running" | "done" | "error";

interface QueueItem {
  musxPath: string;
  fileName: string;
  status: QueueItemStatus;
  stageLabel: string;
  summary: ConversionSummary | null;
  error: string | null;
}

interface LogEntry {
  id: number;
  timestamp: string;
  level: "info" | "stage" | "stderr" | "error" | "success";
  text: string;
}

function baseName(filePath: string): string {
  const parts = filePath.split(/[/\\]/);
  return parts[parts.length - 1] || filePath;
}

function nowTime(): string {
  return new Date().toLocaleTimeString();
}

export default function App() {
  const [queue, setQueue] = useState<QueueItem[]>([]);
  const [preset, setPreset] = useState<"hybrid" | "strict">("hybrid");
  const [openSingleAfter, setOpenSingleAfter] = useState<boolean>(true);
  const [isDragging, setIsDragging] = useState<boolean>(false);
  const [isRunning, setIsRunning] = useState<boolean>(false);
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [errorMsg, setErrorMsg] = useState<string>("");
  const [batchCounts, setBatchCounts] = useState<{
    total: number;
    completed: number;
    succeeded: number;
    failed: number;
  } | null>(null);

  const runningRef = useRef<boolean>(false);
  const logIdRef = useRef<number>(1);
  const logContainerRef = useRef<HTMLDivElement | null>(null);

  const appendLog = (level: LogEntry["level"], text: string) => {
    const id = logIdRef.current++;
    setLogs((prev) => [...prev, { id, timestamp: nowTime(), level, text }]);
  };

  useEffect(() => {
    if (logContainerRef.current) {
      logContainerRef.current.scrollTop = logContainerRef.current.scrollHeight;
    }
  }, [logs]);

  const addRawPaths = async (rawPaths: string[]) => {
    if (runningRef.current || rawPaths.length === 0) {
      return;
    }
    setErrorMsg("");
    try {
      const discovered = await invoke<string[]>("discover_musx_files", {
        paths: rawPaths,
      });
      if (discovered.length === 0) {
        setErrorMsg("No .musx scores were found in the selected files or folders.");
        return;
      }
      setQueue((prev) => {
        const existing = new Set(prev.map((item) => item.musxPath));
        const additions: QueueItem[] = [];
        for (const musxPath of discovered) {
          if (!existing.has(musxPath)) {
            existing.add(musxPath);
            additions.push({
              musxPath,
              fileName: baseName(musxPath),
              status: "pending",
              stageLabel: "Queued",
              summary: null,
              error: null,
            });
          }
        }
        return [...prev, ...additions];
      });
      setBatchCounts(null);
      appendLog("info", `Queued ${discovered.length} .musx file(s).`);
    } catch (err) {
      setErrorMsg(String(err));
      appendLog("error", `Failed to scan dropped/selected paths: ${String(err)}`);
    }
  };

  useEffect(() => {
    let active = true;
    let unlisten: (() => void) | null = null;

    getCurrentWebview()
      .onDragDropEvent((event) => {
        if (!active) return;
        if (event.payload.type === "enter" || event.payload.type === "over") {
          if (!runningRef.current) {
            setIsDragging(true);
          }
        } else if (event.payload.type === "leave") {
          setIsDragging(false);
        } else if (event.payload.type === "drop") {
          setIsDragging(false);
          if (!runningRef.current) {
            void addRawPaths(event.payload.paths);
          }
        }
      })
      .then((fn) => {
        if (!active) {
          fn();
        } else {
          unlisten = fn;
        }
      })
      .catch((err) => {
        appendLog("error", `Native drag-and-drop listener unavailable: ${String(err)}`);
      });

    return () => {
      active = false;
      if (unlisten) {
        unlisten();
      }
    };
  }, []);

  const handleSelectFiles = async () => {
    if (runningRef.current) return;
    const selected = await open({
      multiple: true,
      filters: [{ name: "Finale Score", extensions: ["musx"] }],
    });
    if (Array.isArray(selected)) {
      await addRawPaths(selected);
    } else if (typeof selected === "string") {
      await addRawPaths([selected]);
    }
  };

  const handleSelectFolder = async () => {
    if (runningRef.current) return;
    const selected = await open({
      directory: true,
      multiple: true,
    });
    if (Array.isArray(selected)) {
      await addRawPaths(selected);
    } else if (typeof selected === "string") {
      await addRawPaths([selected]);
    }
  };

  const handleRemoveItem = (musxPath: string) => {
    if (runningRef.current) return;
    setQueue((prev) => prev.filter((item) => item.musxPath !== musxPath));
  };

  const handleClearQueue = () => {
    if (runningRef.current) return;
    setQueue([]);
    setBatchCounts(null);
    setErrorMsg("");
  };

  const handleClearLogs = () => {
    if (runningRef.current) return;
    setLogs([]);
  };

  const handleConvertBatch = async () => {
    if (runningRef.current || queue.length === 0) return;

    runningRef.current = true;
    setIsRunning(true);
    setErrorMsg("");
    setBatchCounts({
      total: queue.length,
      completed: 0,
      succeeded: 0,
      failed: 0,
    });
    setQueue((prev) =>
      prev.map((item) => ({
        ...item,
        status: "pending",
        stageLabel: "Waiting",
        summary: null,
        error: null,
      })),
    );

    const onProgress = new Channel<SidecarProgressEvent>();
    onProgress.onmessage = (event) => {
      switch (event.kind) {
        case "batch_started":
          appendLog("info", `Starting sequential conversion for ${event.total} score(s)...`);
          break;
        case "file_queued":
          setQueue((prev) =>
            prev.map((item) =>
              item.musxPath === event.musx_path
                ? { ...item, status: "running", stageLabel: "Starting sidecar" }
                : item,
            ),
          );
          appendLog("info", `[${event.index}/${event.total}] Processing ${event.file_name}`);
          break;
        case "stage":
          setQueue((prev) =>
            prev.map((item) =>
              item.musxPath === event.musx_path
                ? { ...item, stageLabel: event.stage }
                : item,
            ),
          );
          appendLog(
            event.stage === "error" ? "error" : "stage",
            `[${event.index}/${event.total}] ${event.stage}: ${JSON.stringify(event.payload)}`,
          );
          break;
        case "log":
          appendLog(
            event.stream === "stderr" ? "stderr" : "info",
            `[${event.index}/${event.total}] [${event.stream}] ${event.line}`,
          );
          break;
        case "file_completed":
          setQueue((prev) =>
            prev.map((item) =>
              item.musxPath === event.musx_path
                ? {
                    ...item,
                    status: "done",
                    stageLabel: "Completed",
                    summary: event.summary,
                    error: null,
                  }
                : item,
            ),
          );
          setBatchCounts((prev) =>
            prev
              ? {
                  ...prev,
                  completed: prev.completed + 1,
                  succeeded: prev.succeeded + 1,
                }
              : prev,
          );
          appendLog(
            "success",
            `[${event.index}/${event.total}] Installed ${event.summary.installed_plg_path} (${event.summary.open_target_description})`,
          );
          break;
        case "file_failed":
          setQueue((prev) =>
            prev.map((item) =>
              item.musxPath === event.musx_path
                ? {
                    ...item,
                    status: "error",
                    stageLabel: "Failed",
                    error: event.error,
                  }
                : item,
            ),
          );
          setBatchCounts((prev) =>
            prev
              ? {
                  ...prev,
                  completed: prev.completed + 1,
                  failed: prev.failed + 1,
                }
              : prev,
          );
          appendLog("error", `[${event.index}/${event.total}] Failed: ${event.error}`);
          break;
        case "batch_finished":
          setBatchCounts({
            total: event.total,
            completed: event.total,
            succeeded: event.succeeded,
            failed: event.failed,
          });
          appendLog(
            event.failed > 0 ? "error" : "success",
            `Batch finished: ${event.succeeded} succeeded, ${event.failed} failed.`,
          );
          break;
      }
    };

    try {
      const musxPaths = queue.map((item) => item.musxPath);
      const batchResult = await invoke<BatchConversionResult>("convert_musx_batch", {
        musxPaths,
        preset,
        openAfter: queue.length === 1 ? openSingleAfter : false,
        onProgress,
      });

      const outcomesByPath = new Map(
        batchResult.results.map((r) => [r.musx_path, r]),
      );
      setQueue((prev) =>
        prev.map((item) => {
          const outcome = outcomesByPath.get(item.musxPath);
          if (!outcome) return item;
          return {
            ...item,
            status: outcome.ok ? "done" : "error",
            stageLabel: outcome.ok ? "Completed" : "Failed",
            summary: outcome.summary,
            error: outcome.error,
          };
        }),
      );
    } catch (err) {
      setErrorMsg(String(err));
      appendLog("error", `Batch error: ${String(err)}`);
    } finally {
      runningRef.current = false;
      setIsRunning(false);
    }
  };

  const doneItems = queue.filter((item) => item.status === "done" && item.summary);

  return (
    <main
      style={{
        fontFamily: "system-ui, -apple-system, sans-serif",
        maxWidth: 740,
        margin: "1.5rem auto",
        padding: "0 1rem 2rem",
        color: "#1b1f24",
      }}
    >
      <h1 style={{ marginBottom: "0.35rem" }}>Finale (.musx) to Sibelius Bridge</h1>
      <p style={{ color: "#57606a", marginTop: 0 }}>
        Convert stranded Finale scores into MusicXML (.mxl) and a custom Sibelius ManuScript patch (.plg), then install the patch into Sibelius&apos;s FinaleBridge folder.
      </p>

      <section
        style={{
          border: isDragging ? "2px solid #0969da" : "2px dashed #afb8c1",
          backgroundColor: isDragging ? "#eef6ff" : "#f6f8fa",
          borderRadius: 10,
          padding: "1.25rem",
          marginBottom: "1rem",
          transition: "background-color 120ms ease, border-color 120ms ease",
        }}
      >
        <p style={{ marginTop: 0, marginBottom: "0.75rem", fontWeight: 600 }}>
          Drop .musx files or folders anywhere in this window, or choose below:
        </p>
        <div style={{ display: "flex", gap: "0.6rem", flexWrap: "wrap" }}>
          <button
            type="button"
            disabled={isRunning}
            onClick={() => void handleSelectFiles()}
            style={{
              padding: "0.5rem 0.9rem",
              cursor: isRunning ? "not-allowed" : "pointer",
            }}
          >
            Add .musx Files
          </button>
          <button
            type="button"
            disabled={isRunning}
            onClick={() => void handleSelectFolder()}
            style={{
              padding: "0.5rem 0.9rem",
              cursor: isRunning ? "not-allowed" : "pointer",
            }}
          >
            Add Folder (Recursive)
          </button>
          <button
            type="button"
            disabled={isRunning || queue.length === 0}
            onClick={handleClearQueue}
            style={{
              padding: "0.5rem 0.9rem",
              cursor: isRunning || queue.length === 0 ? "not-allowed" : "pointer",
            }}
          >
            Clear Queue
          </button>
        </div>
      </section>

      <section
        style={{
          display: "grid",
          gridTemplateColumns: "1fr",
          gap: "0.75rem",
          marginBottom: "1rem",
        }}
      >
        <div>
          <label
            htmlFor="preset-select"
            style={{ display: "block", fontWeight: 600, marginBottom: "0.35rem" }}
          >
            Layout Preset
          </label>
          <select
            id="preset-select"
            disabled={isRunning}
            value={preset}
            onChange={(e) => setPreset(e.target.value as "hybrid" | "strict")}
            style={{ padding: "0.45rem", width: "100%" }}
          >
            <option value="hybrid">
              Hybrid (Recommended) — Preserve breaks and custom text; let Magnetic Layout clean dynamics
            </option>
            <option value="strict">
              Strict Finale Match — Lock all Finale X/Y offsets and system/page breaks
            </option>
          </select>
        </div>

        <label style={{ display: "flex", alignItems: "center", gap: "0.5rem", fontSize: "0.92rem" }}>
          <input
            type="checkbox"
            disabled={isRunning || queue.length > 1}
            checked={queue.length <= 1 ? openSingleAfter : false}
            onChange={(e) => setOpenSingleAfter(e.target.checked)}
          />
          <span>
            {queue.length > 1
              ? "Auto-open disabled for multi-score batch runs"
              : "Open generated .mxl in Sibelius (falls back to OS default .mxl association if Sibelius path is not matched)"}
          </span>
        </label>
      </section>

      <div style={{ display: "flex", alignItems: "center", gap: "1rem", marginBottom: "1rem" }}>
        <button
          type="button"
          disabled={queue.length === 0 || isRunning}
          onClick={() => void handleConvertBatch()}
          style={{
            padding: "0.7rem 1.25rem",
            backgroundColor: queue.length === 0 || isRunning ? "#8c959f" : "#0969da",
            color: "#ffffff",
            border: "none",
            borderRadius: 6,
            fontWeight: 600,
            cursor: queue.length === 0 || isRunning ? "not-allowed" : "pointer",
          }}
        >
          {isRunning
            ? "Running Sequential Conversion..."
            : queue.length > 1
              ? `Convert ${queue.length} Scores Sequentially`
              : "Convert & Install Sibelius Patch"}
        </button>

        {batchCounts && (
          <span style={{ fontSize: "0.92rem", color: "#57606a" }}>
            Progress: {batchCounts.completed}/{batchCounts.total} ({batchCounts.succeeded} ok, {batchCounts.failed} failed)
          </span>
        )}
      </div>

      {errorMsg && (
        <div
          style={{
            marginBottom: "1rem",
            padding: "0.75rem",
            backgroundColor: "#ffebe9",
            color: "#cf222e",
            border: "1px solid #ff8182",
            borderRadius: 6,
          }}
        >
          {errorMsg}
        </div>
      )}

      {queue.length > 0 && (
        <section style={{ marginBottom: "1rem" }}>
          <h2 style={{ fontSize: "1rem", marginBottom: "0.5rem" }}>
            Queued Scores ({queue.length})
          </h2>
          <div
            style={{
              border: "1px solid #d0d7de",
              borderRadius: 8,
              overflow: "hidden",
            }}
          >
            {queue.map((item, idx) => (
              <div
                key={item.musxPath}
                style={{
                  padding: "0.65rem 0.85rem",
                  borderTop: idx === 0 ? "none" : "1px solid #d8dee4",
                  backgroundColor: item.status === "running" ? "#f0f7ff" : "#ffffff",
                }}
              >
                <div
                  style={{
                    display: "flex",
                    justifyContent: "space-between",
                    alignItems: "center",
                    gap: "0.75rem",
                  }}
                >
                  <div style={{ minWidth: 0 }}>
                    <div style={{ fontWeight: 600 }}>{item.fileName}</div>
                    <div
                      style={{
                        fontSize: "0.8rem",
                        color: "#57606a",
                        wordBreak: "break-all",
                      }}
                    >
                      {item.musxPath}
                    </div>
                  </div>
                  <div style={{ display: "flex", alignItems: "center", gap: "0.5rem", flexShrink: 0 }}>
                    <span
                      style={{
                        fontSize: "0.82rem",
                        fontWeight: 600,
                        color:
                          item.status === "done"
                            ? "#1a7f37"
                            : item.status === "error"
                              ? "#cf222e"
                              : item.status === "running"
                                ? "#0969da"
                                : "#57606a",
                      }}
                    >
                      {item.stageLabel}
                    </span>
                    <button
                      type="button"
                      disabled={isRunning}
                      onClick={() => handleRemoveItem(item.musxPath)}
                      style={{
                        padding: "0.2rem 0.5rem",
                        fontSize: "0.8rem",
                        cursor: isRunning ? "not-allowed" : "pointer",
                      }}
                    >
                      Remove
                    </button>
                  </div>
                </div>
                {item.error && (
                  <div style={{ marginTop: "0.35rem", fontSize: "0.85rem", color: "#cf222e" }}>
                    {item.error}
                  </div>
                )}
                {item.summary && (
                  <div style={{ marginTop: "0.35rem", fontSize: "0.84rem", color: "#24292f" }}>
                    Breaks: {item.summary.breaks_applied} | Overrides: {item.summary.overrides_applied} | Plugin:{" "}
                    <code>{item.summary.installed_plg_path}</code>
                  </div>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      {doneItems.length > 0 && (
        <section
          style={{
            marginBottom: "1rem",
            padding: "0.9rem 1rem",
            backgroundColor: "#f4f8ff",
            border: "1px solid #cce0ff",
            borderRadius: 8,
          }}
        >
          <h2 style={{ fontSize: "1rem", marginTop: 0, marginBottom: "0.5rem" }}>
            Sibelius Next Step
          </h2>
          <p style={{ margin: 0, fontSize: "0.92rem" }}>
            Open the generated <code>.mxl</code> file in Sibelius, then run{" "}
            <em>Plug-ins → FinaleBridge</em> and choose your score&apos;s patch command.
          </p>
        </section>
      )}

      <section>
        <div
          style={{
            display: "flex",
            justifyContent: "space-between",
            alignItems: "center",
            marginBottom: "0.4rem",
          }}
        >
          <h2 style={{ fontSize: "1rem", margin: 0 }}>Live Sidecar Progress Log</h2>
          <button
            type="button"
            disabled={isRunning || logs.length === 0}
            onClick={handleClearLogs}
            style={{
              padding: "0.25rem 0.6rem",
              fontSize: "0.82rem",
              cursor: isRunning || logs.length === 0 ? "not-allowed" : "pointer",
            }}
          >
            Clear Log
          </button>
        </div>
        <div
          ref={logContainerRef}
          style={{
            height: 210,
            overflowY: "auto",
            backgroundColor: "#0d1117",
            color: "#e6edf3",
            borderRadius: 8,
            padding: "0.75rem",
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
            fontSize: "0.8rem",
            lineHeight: 1.45,
          }}
        >
          {logs.length === 0 ? (
            <div style={{ color: "#8b949e" }}>Waiting for conversion job...</div>
          ) : (
            logs.map((entry) => (
              <div
                key={entry.id}
                style={{
                  color:
                    entry.level === "error" || entry.level === "stderr"
                      ? "#ff7b72"
                      : entry.level === "success"
                        ? "#7ee787"
                        : entry.level === "stage"
                          ? "#79c0ff"
                          : "#e6edf3",
                  wordBreak: "break-word",
                }}
              >
                [{entry.timestamp}] {entry.text}
              </div>
            ))
          )}
        </div>
      </section>
    </main>
  );
}
