import {
  CaseRecord,
  AnchorEvent,
  ModuleStatusRecord,
  UserRecord,
} from "./types";
import { getStoredToken } from "./auth";

export const CASE_ENGINE = process.env.NEXT_PUBLIC_CASE_ENGINE_URL ?? "http://localhost:8000";
export const VOICEGUARD = process.env.NEXT_PUBLIC_VOICEGUARD_URL ?? "http://localhost:8001";
export const SHADOWTRACE = process.env.NEXT_PUBLIC_SHADOWTRACE_URL ?? "http://localhost:8002";
export const CHAINEYE = process.env.NEXT_PUBLIC_CHAINEYE_URL ?? "http://localhost:8003";
export const IS_DEMO = process.env.NEXT_PUBLIC_DEMO === "1";

function getAuthHeaders(): HeadersInit {
  const token = typeof window !== "undefined" ? getStoredToken() : null;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  if (token) {
    headers["Authorization"] = `Bearer ${token}`;
  }
  return headers;
}

const DEMO_CASES: CaseRecord[] = [
  {
    caseId: "DEMO-2026-0001",
    rawCaseId: "00000000-0000-0000-0000-000000000001",
    complainant: "Corporate Fraud (DEMO)",
    modules: ["VG", "CE"],
    status: "CREATED",
    threatTier: "T2",
    lastUpdated: "Demo fixture",
    reportedLoss: "N/A (Demo)",
    evidenceCount: 0,
  },
];

const DEMO_MODULE_STATUSES: ModuleStatusRecord[] = [
  {
    name: "VoiceGuard",
    code: "VG",
    status: "Offline",
    statusColor: "amber",
    metric: "Simulated demo fixture",
  },
  {
    name: "ShadowTrace",
    code: "ST",
    status: "Offline",
    statusColor: "amber",
    metric: "Simulated demo fixture",
  },
  {
    name: "ChainEye",
    code: "CE",
    status: "Offline",
    statusColor: "amber",
    metric: "Simulated demo fixture",
  },
];

export const MOCK_CASES: CaseRecord[] = IS_DEMO ? DEMO_CASES : [];
export const MOCK_ANCHORS: AnchorEvent[] = [];
export const MOCK_MODULE_STATUSES: ModuleStatusRecord[] = IS_DEMO ? DEMO_MODULE_STATUSES : [];

async function fetchJson<T>(url: string, options?: RequestInit): Promise<T> {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 8000);
  try {
    const res = await fetch(url, {
      ...options,
      headers: {
        ...getAuthHeaders(),
        ...(options?.headers || {}),
      },
      signal: controller.signal,
    });
    if (!res.ok) {
      let detail = res.statusText || `HTTP ${res.status}`;
      try {
        const errBody = await res.json();
        detail = errBody.detail || errBody.error || detail;
      } catch {}
      throw new Error(`${detail} (HTTP ${res.status})`);
    }
    return (await res.json()) as T;
  } finally {
    clearTimeout(timeout);
  }
}

export const api = {
  cases: {
    list: async (): Promise<CaseRecord[]> => {
      try {
        const data = await fetchJson<any[]>(`${CASE_ENGINE}/cases`);
        return data.map((c) => {
          const rawId = String(c.case_id || c.caseId || "");
          const formattedId = rawId.startsWith("EOA-") ? rawId : `EOA-${rawId.slice(0, 8)}`;
          return {
            caseId: formattedId,
            rawCaseId: rawId,
            complainant: c.complainant_type || c.complainant || "General Inquiry",
            modules: (c.modules_assigned || c.modules || []).map((m: string) => {
              const up = m.toUpperCase();
              return up === "VOICEGUARD" ? "VG" : up === "SHADOWTRACE" ? "ST" : up === "CHAINEYE" ? "CE" : m;
            }),
            status: c.status || "CREATED",
            threatTier: c.threat_tier || "T2",
            lastUpdated: c.updated_at ? new Date(c.updated_at).toLocaleTimeString() : "Unknown",
            reportedLoss: c.reported_loss || "N/A",
            txHash: (c.anchor_tx_hashes && c.anchor_tx_hashes[0]) || c.tx_hash || undefined,
            ipfsCid: c.ipfs_cid || undefined,
            evidenceHash: c.evidence_hash || undefined,
            evidenceCount: c.evidence_count || 0,
            convergenceScore: c.convergence?.convergence_confidence ?? c.convergence?.score ?? undefined,
          };
        });
      } catch (err) {
        if (IS_DEMO) return DEMO_CASES;
        throw err;
      }
    },

    get: async (id: string): Promise<CaseRecord> => {
      try {
        const res = await fetchJson<any>(`${CASE_ENGINE}/cases/${encodeURIComponent(id)}`);
        const rawId = String(res.case_id || res.caseId || id);
        const formattedId = rawId.startsWith("EOA-") ? rawId : `EOA-${rawId.slice(0, 8)}`;
        return {
          caseId: formattedId,
          rawCaseId: rawId,
          complainant: res.complainant_type || res.complainant || "General Inquiry",
          modules: (res.modules_assigned || res.modules || []).map((m: string) => {
            const up = m.toUpperCase();
            return up === "VOICEGUARD" ? "VG" : up === "SHADOWTRACE" ? "ST" : up === "CHAINEYE" ? "CE" : m;
          }),
          status: res.status || "CREATED",
          threatTier: res.threat_tier || "T2",
          lastUpdated: res.updated_at ? new Date(res.updated_at).toLocaleTimeString() : "Unknown",
          reportedLoss: res.reported_loss || "N/A",
          txHash: (res.anchor_tx_hashes && res.anchor_tx_hashes[0]) || res.tx_hash || undefined,
          ipfsCid: res.ipfs_cid || undefined,
          evidenceHash: res.evidence_hash || undefined,
          evidenceCount: res.evidence_count || 0,
          convergenceScore: res.convergence?.convergence_confidence ?? res.convergence?.score ?? undefined,
          convergence: res.convergence || null,
          auditLog: res.audit_log || [],
        };
      } catch (err) {
        if (IS_DEMO) {
          const match = DEMO_CASES.find((c) => c.caseId === id || c.rawCaseId === id);
          if (match) return match;
        }
        throw err;
      }
    },

    create: async (data: {
      complainant_type: string;
      reported_loss: string;
      modules_assigned: string[];
      threat_tier?: string;
    }): Promise<any> => {
      return fetchJson(`${CASE_ENGINE}/cases`, {
        method: "POST",
        body: JSON.stringify(data),
      });
    },

    submitEvidence: async (
      caseId: string,
      evidence: {
        evidence_id?: string;
        module_id: "voiceguard" | "shadowtrace" | "chaineye";
        verdict: string | Record<string, any>;
        confidence: number | null;
        payload?: Record<string, any>;
        provenance?: {
          mode: "live" | "simulated" | "heuristic";
          provider: string;
          model_id: string;
          model_hash: string;
          canonicalization_version: string;
          tool_version: string;
        };
        artifacts: Array<{
          filename?: string;
          file_type?: string;
          description?: string;
          storage_url?: string;
          artifact_id?: string;
          artifact_type?: string;
          uri?: string;
          sha256?: string;
        }>;
      }
    ): Promise<{ evidence_id: string; hash_sha256: string; case_status: string }> => {
      const verdictStr =
        typeof evidence.verdict === "string" ? evidence.verdict : JSON.stringify(evidence.verdict);
      const body = {
        evidence_id: evidence.evidence_id || crypto.randomUUID(),
        case_id: caseId,
        module_id: evidence.module_id,
        verdict: verdictStr,
        confidence: evidence.confidence,
        payload: evidence.payload || (typeof evidence.verdict === "object" ? evidence.verdict : {}),
        provenance: evidence.provenance || {
          mode: IS_DEMO ? "simulated" : "heuristic",
          provider: `ui.${evidence.module_id}`,
          model_id: "manual-submission",
          model_hash: "none",
          canonicalization_version: "evidence-v1",
          tool_version: "1.0.0",
        },
        artifacts: evidence.artifacts.map((a) => ({
          filename: a.filename || a.artifact_id || "artifact.json",
          file_type: a.file_type || a.artifact_type || "application/json",
          description: a.description || "Uploaded forensic artifact",
          storage_url: a.storage_url || a.uri || null,
        })),
      };
      return fetchJson(`${CASE_ENGINE}/cases/${encodeURIComponent(caseId)}/evidence`, {
        method: "POST",
        body: JSON.stringify(body),
      });
    },

    approve: async (caseId: string, supervisorNotes?: string): Promise<any> => {
      return fetchJson(`${CASE_ENGINE}/cases/${encodeURIComponent(caseId)}/approve`, {
        method: "POST",
        body: JSON.stringify({ supervisor_notes: supervisorNotes || "Approved" }),
      });
    },

    anchor: async (caseId: string): Promise<any> => {
      return fetchJson(`${CASE_ENGINE}/cases/${encodeURIComponent(caseId)}/anchor`, {
        method: "POST",
      });
    },

    downloadPdf: async (caseId: string): Promise<void> => {
      const res = await fetch(`${CASE_ENGINE}/cases/${encodeURIComponent(caseId)}/export?format=pdf`, {
        headers: getAuthHeaders(),
      });
      if (!res.ok) {
        throw new Error(`PDF export failed: HTTP ${res.status} ${res.statusText}`);
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `Case_Report_${caseId}.pdf`;
      a.click();
      window.URL.revokeObjectURL(url);
    },

    downloadFreeze: async (caseId: string, format: "pdf" | "json" = "json"): Promise<void> => {
      const res = await fetch(`${CASE_ENGINE}/cases/${encodeURIComponent(caseId)}/freeze-request?fmt=${format}`, {
        headers: getAuthHeaders(),
      });
      if (!res.ok) {
        throw new Error(`Freeze request export failed: HTTP ${res.status} ${res.statusText}`);
      }
      const blob = await res.blob();
      const url = window.URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `Emergency_Freeze_Request_${caseId}.${format}`;
      a.click();
      window.URL.revokeObjectURL(url);
    },
  },

  anchors: {
    recent: async (): Promise<AnchorEvent[]> => {
      if (IS_DEMO) return [];
      const cases = await api.cases.list();
      const events: AnchorEvent[] = [];
      for (const c of cases) {
        if (c.txHash && c.status === "ANCHORED") {
          events.push({
            id: c.rawCaseId || c.caseId,
            caseId: c.caseId,
            moduleName: "ChainEye",
            txHash: c.txHash,
            timestamp: c.lastUpdated,
            verified: false,
          });
        }
      }
      return events;
    },
  },

  modules: {
    statuses: async (): Promise<ModuleStatusRecord[]> => {
      if (IS_DEMO) return DEMO_MODULE_STATUSES;
      const health = await api.health.all();
      return [
        {
          name: "VoiceGuard",
          code: "VG",
          status: health.voiceguard.status === "ok" ? "Operational" : "Offline",
          statusColor: health.voiceguard.status === "ok" ? "green" : "crimson",
          metric: health.voiceguard.status === "ok" ? "Online" : "Unreachable",
        },
        {
          name: "ShadowTrace",
          code: "ST",
          status: health.shadowtrace.status === "ok" ? "Operational" : "Offline",
          statusColor: health.shadowtrace.status === "ok" ? "green" : "crimson",
          metric: health.shadowtrace.status === "ok" ? "Online" : "Unreachable",
        },
        {
          name: "ChainEye",
          code: "CE",
          status: health.chaineye.status === "ok" ? "Operational" : "Offline",
          statusColor: health.chaineye.status === "ok" ? "green" : "crimson",
          metric: health.chaineye.status === "ok" ? "Online" : "Unreachable",
        },
      ];
    },
  },

  health: {
    all: async () => {
      const probe = async (url: string, service: string) => {
        try {
          return await fetchJson<{ status: string; service: string }>(url);
        } catch {
          return { status: "offline", service };
        }
      };
      const [ce, vg, cy, st] = await Promise.all([
        probe(`${CASE_ENGINE}/health`, "case-engine"),
        probe(`${VOICEGUARD}/health`, "voiceguard"),
        probe(`${CHAINEYE}/health`, "chaineye"),
        probe(`${SHADOWTRACE}/health`, "shadowtrace"),
      ]);
      return { caseEngine: ce, voiceguard: vg, chaineye: cy, shadowtrace: st };
    },
  },

  settings: {
    getSystemStatus: async () => {
      return fetchJson(`${CASE_ENGINE}/ready`);
    },
    listUsers: async (): Promise<UserRecord[]> => {
      return fetchJson<UserRecord[]>(`${CASE_ENGINE}/users`);
    },
  },
};
