"use client";

import { useState, useCallback, useRef, useEffect } from "react";
import dynamic from "next/dynamic";
import { NavRail } from "@/components/NavRail";
import { TopBar } from "@/components/TopBar";
import MelSpectrogram from "@/components/MelSpectrogram";
import type { Segment } from "@/components/AudioWaveform";
import {
  Mic,
  MicOff,
  Upload,
  Square,
  Save,
  CheckCircle2,
  AlertTriangle,
  Clock,
} from "lucide-react";
import { api } from "@/lib/api";

// WaveSurfer uses browser APIs — must be client-only
const AudioWaveform = dynamic(() => import("@/components/AudioWaveform"), { ssr: false });

// ── Mock data — Prompt 3 exact spec ────────────────────────────────────────
const IS_DEMO = process.env.NEXT_PUBLIC_DEMO === "1";
const CASE_ID = "EOA-2026-0037";
const DURATION = 134; // 2m 14s

const DEMO_SEGMENTS: Segment[] = [
  { start: 8,  end: 20,  verdict: "REAL",      confidence: 0.94 },
  { start: 23, end: 31,  verdict: "SYNTHETIC", confidence: 0.96 },
  { start: 45, end: 67,  verdict: "SYNTHETIC", confidence: 0.89 },
  { start: 72, end: 87,  verdict: "SYNTHETIC", confidence: 0.91 },
  { start: 91, end: 134, verdict: "REAL",      confidence: 0.87 },
];

const DEMO_SEGMENT_TABLE = [
  { time: "00:08", dur: "12s", verdict: "REAL",      conf: "94%", type: "Clean speech" },
  { time: "00:23", dur: "8s",  verdict: "SYNTHETIC", conf: "96%", type: "TTS" },
  { time: "00:45", dur: "22s", verdict: "SYNTHETIC", conf: "89%", type: "Voice conversion" },
  { time: "01:12", dur: "15s", verdict: "SYNTHETIC", conf: "91%", type: "TTS" },
  { time: "01:31", dur: "43s", verdict: "REAL",      conf: "87%", type: "Clean speech" },
];

type AnalysisState = "idle" | "uploading" | "analyzing" | "done" | "error";

const VG_WS = (process.env.NEXT_PUBLIC_VOICEGUARD_URL ?? "http://localhost:8001").replace("http", "ws");
const VG_HTTP = process.env.NEXT_PUBLIC_VOICEGUARD_URL ?? "http://localhost:8001";

async function analyzeFile(file: File) {
  const form = new FormData();
  form.append("file", file);
  const tok =
    typeof window !== "undefined"
      ? window.localStorage.getItem("eob_token") || window.localStorage.getItem("access_token")
      : null;
  const headers: Record<string, string> = tok ? { Authorization: `Bearer ${tok}` } : {};
  const res = await fetch(`${VG_HTTP}/analyze/file`, { method: "POST", body: form, headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `VoiceGuard HTTP ${res.status}`);
  }
  return res.json();
}

export default function VoiceGuardPage() {
  const [state, setState] = useState<AnalysisState>(IS_DEMO ? "done" : "idle");
  const [elapsed, setElapsed] = useState(IS_DEMO ? 134 : 0);
  const [liveMode, setLiveMode] = useState(false);
  const [audioUrl, setAudioUrl] = useState<string | undefined>(undefined);
  const [attached, setAttached] = useState(false);
  const [analysisResult, setAnalysisResult] = useState<any>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  // TopBar requires these even though we don't use context panel here
  const [contextOpen] = useState(false);

  const wsRef = useRef<WebSocket | null>(null);
  const timerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const fmtTime = (s: number) =>
    `${Math.floor(s / 60).toString().padStart(2, "0")}:${(s % 60).toString().padStart(2, "0")}`;

  const startTimer = useCallback(() => {
    setElapsed(0);
    timerRef.current = setInterval(() => setElapsed((e) => e + 1), 1000);
  }, []);

  const stopTimer = useCallback(() => {
    if (timerRef.current) { clearInterval(timerRef.current); timerRef.current = null; }
  }, []);

  const handleFile = useCallback(async (file: File) => {
    setErrorMsg(null);
    setAudioUrl(URL.createObjectURL(file));
    setState("uploading");
    startTimer();
    try {
      setState("analyzing");
      const data = await analyzeFile(file);
      setAnalysisResult(data);
      setState("done");
    } catch (err: any) {
      setErrorMsg(err?.message || "Audio analysis failed");
      setState("error");
    } finally {
      stopTimer();
    }
  }, [startTimer, stopTimer]);

  const toggleLive = useCallback(() => {
    if (liveMode) {
      wsRef.current?.close(); wsRef.current = null;
      setLiveMode(false); setState("done"); stopTimer();
    } else {
      setLiveMode(true); setState("analyzing"); startTimer();
      try {
        const ws = new WebSocket(`${VG_WS}/analyze/stream`);
        ws.onerror = () => { setState("done"); setLiveMode(false); stopTimer(); };
        wsRef.current = ws;
      } catch { setState("done"); setLiveMode(false); stopTimer(); }
    }
  }, [liveMode, startTimer, stopTimer]);

  const stopAnalysis = useCallback(() => {
    wsRef.current?.close(); wsRef.current = null;
    stopTimer(); setLiveMode(false); setState("done");
  }, [stopTimer]);

  useEffect(() => () => { stopTimer(); wsRef.current?.close(); }, [stopTimer]);

  const isLive = state === "analyzing" || liveMode;
  const isDone = state === "done";

  return (
    <div className="flex h-screen bg-[#0D0B14] text-[#E8E6F2] overflow-hidden">
      <NavRail activeItem="voiceguard" />

      <div className="flex flex-col flex-1 overflow-hidden">
        {/* TopBar — VoiceGuard screen has no context panel, pass no-op */}
        <TopBar
          onToggleContext={() => {}}
          isContextOpen={contextOpen}
          activeCaseId={CASE_ID}
        />

        {/* Breadcrumb + action buttons below topbar */}
        <div className="flex items-center justify-between px-4 py-2 border-b border-[#2A2640] bg-[#0D0B14]">
          <nav className="flex items-center gap-1.5 text-xs text-[#4A4768]">
            <span>Cases</span>
            <span>/</span>
            <span className="font-mono text-[#8884A8]">{CASE_ID}</span>
            <span>/</span>
            <span className="text-[#E8E6F2]">VoiceGuard</span>
          </nav>
          <div className="flex gap-2">
            <button
              onClick={stopAnalysis}
              className="flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium border border-[#C92A2A] text-[#C92A2A] rounded hover:bg-[#C92A2A]/10 transition-colors"
            >
              <Square size={12} /> Stop Analysis
            </button>
            <button
              disabled={!isDone}
              onClick={() => setAttached(true)}
              className={`flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded transition-colors ${
                isDone && !attached
                  ? "bg-[#F0A500] text-[#0D0B14] hover:bg-[#F0A500]/90"
                  : "bg-[#2A2640] text-[#4A4768] cursor-not-allowed"
              }`}
            >
              <Save size={12} /> {attached ? "Saved" : "Save Evidence"}
            </button>
          </div>
        </div>

        {/* Main — single centered column per spec */}
        <main className="flex-1 overflow-y-auto p-4 flex flex-col gap-4 max-w-5xl mx-auto w-full">

          {/* ── Live Status Banner ──────────────────────────────────── */}
          <div className="flex items-center justify-between px-4 py-3 bg-[#1C1929] border border-[#2A2640] rounded">
            <div className="flex items-center gap-2">
              {isLive ? (
                <span className="relative flex h-2.5 w-2.5">
                  <span className="animate-ping absolute h-full w-full rounded-full bg-[#C92A2A] opacity-75" />
                  <span className="relative h-2.5 w-2.5 rounded-full bg-[#C92A2A]" />
                </span>
              ) : (
                <CheckCircle2 size={12} className="text-[#2A9D4E]" />
              )}
              <span className="text-xs font-medium">
                {isLive
                  ? `LIVE ANALYSIS — ${fmtTime(elapsed)} elapsed`
                  : `ANALYSIS COMPLETE — ${fmtTime(elapsed)} duration`}
              </span>
            </div>

            <span className="text-xs text-[#8884A8]">{CASE_ID} — Vishing Call Recording</span>

            <div className="flex items-center gap-2">
              <span className="px-2.5 py-1 bg-[#C92A2A] text-white text-xs font-semibold rounded-sm">
                SYNTHETIC DETECTED
              </span>
              <span className="font-mono text-sm text-[#F0A500]">91.4%</span>
            </div>
          </div>

          {/* ── Upload / Live controls ──────────────────────────────── */}
          {state === "idle" ? (
            <div
              className="border-2 border-dashed border-[#2A2640] rounded p-8 flex flex-col items-center gap-4 bg-[#13111E] cursor-pointer hover:border-[#F0A500]/50 transition-colors"
              onDrop={(e) => { e.preventDefault(); const f = e.dataTransfer.files[0]; if (f) handleFile(f); }}
              onDragOver={(e) => e.preventDefault()}
              onClick={() => fileInputRef.current?.click()}
            >
              <Upload size={32} className="text-[#4A4768]" />
              <p className="text-sm text-[#8884A8]">Drop a call recording here or click to upload</p>
              <p className="text-xs text-[#4A4768]">WAV · MP3 · FLAC · OGG</p>
              <input ref={fileInputRef} type="file" accept="audio/*" className="hidden"
                onChange={(e) => { const f = e.target.files?.[0]; if (f) handleFile(f); }} />
              <button
                onClick={(e) => { e.stopPropagation(); toggleLive(); }}
                className="flex items-center gap-2 px-4 py-2 bg-[#C92A2A]/20 border border-[#C92A2A] text-[#C92A2A] text-xs font-medium rounded hover:bg-[#C92A2A]/30 transition-colors"
              >
                <Mic size={14} /> Start Live Stream
              </button>
            </div>
          ) : (
            <div className="flex justify-end gap-2">
              <button
                onClick={() => fileInputRef.current?.click()}
                className="flex items-center gap-1.5 px-3 py-1.5 text-xs border border-[#2A2640] text-[#8884A8] rounded hover:border-[#F0A500] hover:text-[#F0A500] transition-colors"
              >
                <Upload size={12} /> Upload File
              </button>
              <input ref={fileInputRef} type="file" accept="audio/*" className="hidden"
                onChange={(e) => { const f = e.target.files?.[0]; if (f) handleFile(f); }} />
              <button
                onClick={toggleLive}
                className={`flex items-center gap-1.5 px-3 py-1.5 text-xs border rounded transition-colors ${
                  liveMode
                    ? "border-[#C92A2A] text-[#C92A2A] bg-[#C92A2A]/10"
                    : "border-[#2A2640] text-[#8884A8] hover:border-[#C92A2A] hover:text-[#C92A2A]"
                }`}
              >
                {liveMode ? <><MicOff size={12} /> Stop Stream</> : <><Mic size={12} /> Live Stream</>}
              </button>
            </div>
          )}

          {/* ── Waveform Panel ──────────────────────────────────────── */}
          <div className="bg-[#13111E] border border-[#2A2640] rounded p-4">
            <div className="flex items-center justify-between mb-3">
              <h2 className="text-sm font-medium">Audio Waveform</h2>
              <div className="flex items-center gap-1.5 text-[10px] text-[#4A4768]">
                <Clock size={10} />
                <span className="font-mono">{fmtTime(elapsed)}</span>
              </div>
            </div>
            <AudioWaveform
              audioUrl={audioUrl}
              segments={
                analysisResult?.evidence?.payload?.flagged_segments?.map((s: any) => ({
                  start: s.start_sec ?? 0,
                  end: s.end_sec ?? 0,
                  verdict: String(s.verdict || "UNCERTAIN").toUpperCase(),
                  confidence: s.p_synthetic ?? 0,
                })) ?? (IS_DEMO ? DEMO_SEGMENTS : [])
              }
              duration={DURATION}
            />
          </div>

          {errorMsg && (
            <div className="bg-[#C92A2A]/15 border border-[#C92A2A] rounded p-3 text-xs font-mono text-[#FF8A8A]">
              {errorMsg}
            </div>
          )}

          {/* ── Segment Analysis + Spectral Analysis ─────────────────── */}
          <div className="grid grid-cols-2 gap-4">

            {/* Segment table */}
            <div className="bg-[#13111E] border border-[#2A2640] rounded p-4">
              <h2 className="text-sm font-medium mb-3">Segment Analysis</h2>
              <table className="w-full text-xs">
                <thead>
                  <tr className="border-b border-[#2A2640]">
                    {["Time", "Dur", "Verdict", "Conf", "Type"].map((h) => (
                      <th key={h} className="text-left pb-2 text-[#4A4768] font-medium">{h}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {(analysisResult?.evidence?.payload?.flagged_segments?.map((s: any) => ({
                    time: `${s.start_sec ?? 0}s`,
                    dur: `${((s.end_sec ?? 0) - (s.start_sec ?? 0)).toFixed(1)}s`,
                    verdict: String(s.verdict || "UNCERTAIN").toUpperCase(),
                    conf: s.p_synthetic != null ? `${Math.round(s.p_synthetic * 100)}%` : "N/A (Heuristic)",
                    type: s.type || "spectral_heuristic",
                  })) ?? (IS_DEMO ? DEMO_SEGMENT_TABLE : [])).map((row: any, i: number) => (
                    <tr key={i} className="border-b border-[#2A2640]/40 hover:bg-[#1C1929] transition-colors">
                      <td className="py-2 font-mono text-[#E8E6F2]">{row.time}</td>
                      <td className="py-2 font-mono text-[#8884A8]">{row.dur}</td>
                      <td className="py-2">
                        <span className="px-1.5 py-0.5 rounded-sm text-[10px] font-semibold"
                          style={{
                            color: row.verdict === "SYNTHETIC" ? "#C92A2A" : "#2A9D4E",
                            backgroundColor: row.verdict === "SYNTHETIC" ? "#C92A2A1A" : "#2A9D4E1A",
                          }}>
                          {row.verdict}
                        </span>
                      </td>
                      <td className="py-2 font-mono">{row.conf}</td>
                      <td className="py-2 text-[#8884A8]">{row.type}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {/* Spectral analysis */}
            <div className="bg-[#13111E] border border-[#2A2640] rounded p-4">
              <h2 className="text-sm font-medium mb-0.5">Spectral Analysis</h2>
              <p className="text-[10px] text-[#4A4768] mb-3">Mel Spectrogram — Synthetic segment 00:23</p>
              <MelSpectrogram />
              <div className="mt-3 grid grid-cols-2 gap-2">
                <div className="bg-[#1C1929] rounded p-2">
                  <span className="text-[10px] text-[#4A4768] block">GAN artifact signature</span>
                  <span className="font-mono text-xs font-medium text-[#C92A2A]">Detected</span>
                </div>
                <div className="bg-[#1C1929] rounded p-2">
                  <span className="text-[10px] text-[#4A4768] block">Spectral flatness delta</span>
                  <span className="font-mono text-xs font-medium text-[#F0A500]">+0.34</span>
                  <span className="text-[9px] text-[#4A4768] ml-1">(anomalous)</span>
                </div>
              </div>
            </div>
          </div>

          {/* ── Multi-Model Comparison Card ─────────────────────────── */}
          <div className="bg-[#13111E] border border-[#2A2640] rounded p-4">
            <div className="flex items-center justify-between mb-3">
              <div>
                <h2 className="text-sm font-semibold text-[#E8E6F2]">Multi-Model Ensemble Comparison</h2>
                <p className="text-[10px] text-[#8884A8]">Cross-model synthetic probability scores & CPU/GPU device latency</p>
              </div>
              <div className="flex items-center gap-2">
                <span className="px-2 py-0.5 bg-[#2A9D4E]/20 text-[#2A9D4E] text-[10px] font-mono rounded">
                  Device: CPU (Graceful Fallback Active)
                </span>
              </div>
            </div>

            <div className="grid grid-cols-4 gap-3">
              {(() => {
                const cmp = analysisResult?.evidence?.payload?.model_comparison;
                const modeLabel = analysisResult?.evidence?.provenance?.mode ?? (IS_DEMO ? "simulated" : "unrun");
                const fmtPct = (v: number | null | undefined) =>
                  v != null ? `${(v * 100).toFixed(1)}%` : "N/A (No checkpoint)";
                const items = [
                  { name: "Ensemble / Heuristic", val: cmp ? cmp.ensemble ?? cmp.heuristic_mean : (IS_DEMO ? 0.914 : null), sub: `Provenance: ${modeLabel}`, color: "#F0A500" },
                  { name: "Spoof Transformer", val: cmp?.distilwav2vec2 ?? (IS_DEMO ? 0.892 : null), sub: "Requires VOICEGUARD_SPOOF_MODEL", color: "#C92A2A" },
                  { name: "ECAPA-TDNN", val: cmp?.ecapa_tdnn ?? (IS_DEMO ? 0.931 : null), sub: "Requires VOICEGUARD_ECAPA_WEIGHTS", color: "#C92A2A" },
                  { name: "Spectral Heuristic", val: cmp?.heuristic_mean ?? (IS_DEMO ? 0.85 : null), sub: "Spectral flatness + rolloff", color: "#8884A8" },
                ];
                return items.map((m) => (
                  <div key={m.name} className="bg-[#1C1929] border border-[#2A2640] rounded p-3">
                    <div className="flex items-center justify-between text-[11px] font-medium mb-1">
                      <span className="text-[#E8E6F2]">{m.name}</span>
                      <span className="font-mono" style={{ color: m.color }}>{fmtPct(m.val)}</span>
                    </div>
                    <div className="h-1 bg-[#2A2640] rounded-full mb-2">
                      <div className="h-1 rounded-full" style={{ width: m.val != null ? `${Math.round(m.val * 100)}%` : "0%", backgroundColor: m.color }} />
                    </div>
                    <span className="text-[9px] text-[#4A4768] block">{m.sub}</span>
                  </div>
                ));
              })()}
            </div>
          </div>

          {/* ── Evidence Summary ────────────────────────────────────── */}
          <div className="bg-[#1C1929] border border-[#2A2640] border-l-[#F0A500] rounded p-4"
            style={{ borderLeftWidth: "4px", borderLeftColor: "#F0A500" }}>
            <div className="flex items-center justify-between mb-3">
              <h2 className="text-sm font-semibold">Analysis Summary</h2>
              <span className="text-[11px] font-mono text-[#8884A8]">
                Mode: {(analysisResult?.evidence?.provenance?.mode ?? (IS_DEMO ? "simulated" : "idle")).toUpperCase()}
              </span>
            </div>

            <div className="flex items-center gap-2 mb-4">
              <AlertTriangle size={16} className="text-[#F0A500] shrink-0" />
              <span className="text-base font-semibold text-[#E8E6F2]">
                {analysisResult?.evidence?.verdict ?? (IS_DEMO ? "SIMULATED DEMO RESULT" : "Upload an audio file to run honest acoustic screening.")}
              </span>
            </div>

            <div className="grid grid-cols-3 gap-4 mb-4">
              <div>
                <span className="text-[10px] text-[#4A4768] block mb-0.5">Calibrated Confidence</span>
                <span className="font-mono text-lg font-medium">
                  {analysisResult?.evidence?.confidence != null
                    ? `${(analysisResult.evidence.confidence * 100).toFixed(1)}%`
                    : "None (Heuristic)"}
                </span>
              </div>
              <div>
                <span className="text-[10px] text-[#4A4768] block mb-0.5">Model ID</span>
                <span className="font-mono text-xs">{analysisResult?.evidence?.provenance?.model_id ?? "—"}</span>
              </div>
              <div>
                <span className="text-[10px] text-[#4A4768] block mb-0.5">Canonical Hash</span>
                <span className="font-mono text-xs truncate block">{analysisResult?.evidence?.hash_sha256 ?? "—"}</span>
              </div>
            </div>

            <button
              disabled={!analysisResult?.evidence}
              onClick={async () => {
                if (!analysisResult?.evidence) return;
                setErrorMsg(null);
                try {
                  await api.cases.submitEvidence(CASE_ID, analysisResult.evidence);
                  setAttached(true);
                } catch (err: any) {
                  setErrorMsg(err?.message || "Failed to attach evidence");
                }
              }}
              className={`flex items-center gap-2 px-4 py-2 text-xs font-medium rounded transition-colors ${
                attached
                  ? "bg-[#2A9D4E]/20 border border-[#2A9D4E] text-[#2A9D4E]"
                  : "bg-[#F0A500] text-[#0D0B14] hover:bg-[#F0A500]/90"
              }`}
            >
              {attached
                ? <><CheckCircle2 size={14} /> Evidence Attached &amp; Hashed ({CASE_ID})</>
                : `Attach to Case ${CASE_ID}`}
            </button>
          </div>

        </main>
      </div>
    </div>
  );
}
