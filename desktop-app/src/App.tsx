import React, { useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";

interface ConversionSummary {
  mxl_path: string;
  plg_path: string;
  breaks_applied: number;
  overrides_applied: number;
  warnings: string[];
}

export default function App() {
  const [musxPath, setMusxPath] = useState<string>("");
  const [preset, setPreset] = useState<"hybrid" | "strict">("hybrid");
  const [status, setStatus] = useState<"idle" | "running" | "done" | "error">("idle");
  const [summary, setSummary] = useState<ConversionSummary | null>(null);
  const [errorMsg, setErrorMsg] = useState<string>("");

  const handleSelectFile = async () => {
    const selected = await open({
      multiple: false,
      filters: [{ name: "Finale Score", extensions: ["musx"] }],
    });
    if (typeof selected === "string") {
      setMusxPath(selected);
      setStatus("idle");
      setSummary(null);
    }
  };

  const handleConvert = async () => {
    if (!musxPath) return;
    setStatus("running");
    setErrorMsg("");

    try {
      const result = await invoke<ConversionSummary>("convert_musx_score", {
        musxPath,
        preset,
      });
      setSummary(result);
      setStatus("done");
    } catch (err) {
      setErrorMsg(String(err));
      setStatus("error");
    }
  };

  return (
    <main style={{ fontFamily: "system-ui, sans-serif", maxWidth: 640, margin: "2rem auto", padding: "0 1rem" }}>
      <h1>Finale (.musx) → Sibelius Bridge</h1>
      <p style={{ color: "#555" }}>
        Convert stranded Finale scores into MusicXML + a custom Sibelius layout patch—no Finale installation required.
      </p>

      <div style={{ border: "2px dashed #bbb", borderRadius: 8, padding: "1.5rem", marginBottom: "1rem" }}>
        <button onClick={handleSelectFile} style={{ padding: "0.5rem 1rem", cursor: "pointer" }}>
          Choose .musx File
        </button>
        {musxPath && <p style={{ marginTop: "0.75rem", wordBreak: "break-all" }}>Selected: <strong>{musxPath}</strong></p>}
      </div>

      <div style={{ marginBottom: "1.25rem" }}>
        <label style={{ display: "block", fontWeight: 600, marginBottom: "0.4rem" }}>Layout Preset</label>
        <select
          value={preset}
          onChange={(e) => setPreset(e.target.value as "hybrid" | "strict")}
          style={{ padding: "0.4rem", width: "100%" }}
        >
          <option value="hybrid">Hybrid (Recommended) — Preserve breaks & custom text; let Magnetic Layout clean dynamics</option>
          <option value="strict">Strict Finale Match — Lock all Finale X/Y offsets and system/page breaks</option>
        </select>
      </div>

      <button
        disabled={!musxPath || status === "running"}
        onClick={handleConvert}
        style={{
          padding: "0.7rem 1.25rem",
          backgroundColor: "#0066cc",
          color: "#fff",
          border: "none",
          borderRadius: 6,
          cursor: musxPath ? "pointer" : "not-allowed",
        }}
      >
        {status === "running" ? "Converting & Installing Sibelius Patch..." : "Convert & Open in Sibelius"}
      </button>

      {status === "error" && (
        <div style={{ marginTop: "1rem", padding: "0.75rem", background: "#fee", color: "#900", borderRadius: 6 }}>
          {errorMsg}
        </div>
      )}

      {status === "done" && summary && (
        <div style={{ marginTop: "1.25rem", padding: "1rem", background: "#f4f8ff", borderRadius: 8, border: "1px solid #cce0ff" }}>
          <h3 style={{ marginTop: 0 }}>Ready in Sibelius</h3>
          <ul>
            <li><strong>System/Page Breaks Queued:</strong> {summary.breaks_applied}</li>
            <li><strong>Coordinate Overrides Queued:</strong> {summary.overrides_applied}</li>
            <li><strong>Plugin Installed At:</strong> <code>{summary.plg_path}</code></li>
          </ul>
          <p style={{ marginBottom: 0 }}>
            <strong>Final Step:</strong> Once the score opens in Sibelius, go to{" "}
            <em>Plug-ins → FinaleBridge</em> and click your score&apos;s patch command.
          </p>
        </div>
      )}
    </main>
  );
}
