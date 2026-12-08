import React, { useState, useEffect, useCallback, useRef } from 'react';
import {
  Activity,
  Bot,
  CheckCircle2,
  AlertTriangle,
  RefreshCw,
  ShieldCheck,
  Database,
  HardDrive,
  PhoneIncoming,
  PhoneOutgoing,
  PhoneOff,
  Coins,
  FileText,
  Wrench,
  Eye,
  EyeOff,
  Terminal,
  BookOpen,
  Ban,
  Volume2,
  Download,
  Upload,
  Search,
  Trash2,
  Power,
  Layers,
} from 'lucide-react';
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Separator } from '@/components/ui/separator';

const DEFAULT_DEV_API_BASE =
  import.meta.env.VITE_DEV_VOICE_API_URL || '/dev-voice-api';

function maskPhoneClient(phone) {
  if (!phone) return '—';
  return phone;
}

function fmtCurrency(amount, currency = 'INR') {
  const n = Number(amount || 0);
  return `${currency} ${n.toFixed(4)}`;
}

function fmtTime(iso) {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

export default function DevVoiceAgentTab() {
  const [baseUrl, setBaseUrl] = useState(() => {
    try {
      return localStorage.getItem('dev_voice_api_url') || DEFAULT_DEV_API_BASE;
    } catch {
      return DEFAULT_DEV_API_BASE;
    }
  });
  const [bearerToken, setBearerToken] = useState(() => {
    try {
      return localStorage.getItem('dev_voice_bearer_token') || '';
    } catch {
      return '';
    }
  });
  const [showToken, setShowToken] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(() => {
    try {
      return Boolean((localStorage.getItem('dev_voice_bearer_token') || '').trim());
    } catch {
      return false;
    }
  });

  const [health, setHealth] = useState(null);
  const [voiceStatus, setVoiceStatus] = useState(null);
  const [usageSummary, setUsageSummary] = useState(null);
  const [latencySummary, setLatencySummary] = useState(null);
  const [calls, setCalls] = useState([]);
  const [selectedCallId, setSelectedCallId] = useState('');
  const [callDetail, setCallDetail] = useState(null);
  const [callTranscript, setCallTranscript] = useState([]);
  const [callRecording, setCallRecording] = useState(null);
  const [localAudioAvailable, setLocalAudioAvailable] = useState(false);
  const [audioBlobUrl, setAudioBlobUrl] = useState('');
  const [audioError, setAudioError] = useState('');
  const loadedAudioKeyRef = useRef('');
  const audioUrlRef = useRef('');

  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState('');
  const [authWarning, setAuthWarning] = useState('');

  // Inbound webhook simulation state (local testing when signature validation is disabled)
  const [simCallUuid, setSimCallUuid] = useState(() => `inbound-test-${Date.now().toString().slice(-6)}`);
  const [simFrom, setSimFrom] = useState('+919876543210');
  const [simTo, setSimTo] = useState('+910000000000');
  const [simResponse, setSimResponse] = useState('');
  const [simStatus, setSimStatus] = useState('');
  const [isSimulating, setIsSimulating] = useState(false);

  // Outbound & Transfer test state
  const [outToNumber, setOutToNumber] = useState('+919876543210');
  const [outFromNumber, setOutFromNumber] = useState('');
  const [actionResult, setActionResult] = useState('');
  const [showGuide, setShowGuide] = useState(true);

  // Enterprise Knowledge Base state
  const [kbDocs, setKbDocs] = useState([]);
  const [kbFile, setKbFile] = useState(null);
  const [kbProject, setKbProject] = useState('');
  const [kbCategory, setKbCategory] = useState('');
  const [kbUploading, setKbUploading] = useState(false);
  const [kbActionMsg, setKbActionMsg] = useState('');
  const [kbSearchQuery, setKbSearchQuery] = useState('');
  const [kbSearchResults, setKbSearchResults] = useState(null);
  const [kbSelectedDocDetail, setKbSelectedDocDetail] = useState(null);

  const cleanBase = baseUrl.trim().replace(/\/+$/, '') || '/dev-voice-api';

  const saveConnectionPrefs = (nextUrl, nextToken) => {
    try {
      localStorage.setItem('dev_voice_api_url', nextUrl);
      localStorage.setItem('dev_voice_bearer_token', nextToken);
    } catch {
      // ignore storage errors
    }
  };

  const apiFetch = useCallback(
    async (path, options = {}) => {
      const headers = { ...(options.headers || {}) };
      if (bearerToken.trim()) {
        headers.Authorization = `Bearer ${bearerToken.trim()}`;
      }
      const res = await fetch(`${cleanBase}${path}`, {
        ...options,
        headers,
      });
      const text = await res.text();
      let data = null;
      try {
        data = text ? JSON.parse(text) : null;
      } catch {
        data = text;
      }
      return { ok: res.ok, status: res.status, data, rawText: text };
    },
    [cleanBase, bearerToken]
  );

  const loadSelectedCallDetails = useCallback(
    async (callId) => {
      if (!callId || !bearerToken.trim()) return;
      setSelectedCallId(callId);
      try {
        const [detailRes, trRes, recRes] = await Promise.all([
          apiFetch(`/api/calls/${encodeURIComponent(callId)}`),
          apiFetch(`/api/calls/${encodeURIComponent(callId)}/transcript`),
          apiFetch(`/api/calls/${encodeURIComponent(callId)}/recording`),
        ]);
        if (detailRes.ok && detailRes.data) setCallDetail(detailRes.data);
        else setCallDetail(null);

        if (trRes.ok && trRes.data?.turns) setCallTranscript(trRes.data.turns);
        else setCallTranscript([]);

        if (recRes.ok && recRes.data?.recording) {
          setCallRecording(recRes.data.recording);
          const hasLocalAudio = Boolean(recRes.data.local_audio_available);
          setLocalAudioAvailable(hasLocalAudio);
          const audioKey = `${callId}:${recRes.data.recording.size_bytes || 0}`;
          if (hasLocalAudio) {
            if (loadedAudioKeyRef.current !== audioKey || !audioUrlRef.current) {
              setAudioError('');
              const audioResp = await fetch(
                `${cleanBase}/api/calls/${encodeURIComponent(callId)}/recording/audio`,
                { headers: { Authorization: `Bearer ${bearerToken.trim()}` } }
              );
              if (audioResp.ok) {
                const rawBlob = await audioResp.blob();
                const wavBlob = new Blob([rawBlob], { type: 'audio/wav' });
                const nextUrl = URL.createObjectURL(wavBlob);
                if (audioUrlRef.current) {
                  URL.revokeObjectURL(audioUrlRef.current);
                }
                audioUrlRef.current = nextUrl;
                loadedAudioKeyRef.current = audioKey;
                setAudioBlobUrl(nextUrl);
              } else {
                setAudioError(`Audio fetch failed (HTTP ${audioResp.status})`);
              }
            }
          } else if (loadedAudioKeyRef.current) {
            loadedAudioKeyRef.current = '';
            if (audioUrlRef.current) {
              URL.revokeObjectURL(audioUrlRef.current);
              audioUrlRef.current = '';
            }
            setAudioBlobUrl('');
          }
        } else {
          setCallRecording(null);
          setLocalAudioAvailable(false);
          if (loadedAudioKeyRef.current) {
            loadedAudioKeyRef.current = '';
            if (audioUrlRef.current) {
              URL.revokeObjectURL(audioUrlRef.current);
              audioUrlRef.current = '';
            }
            setAudioBlobUrl('');
          }
        }
      } catch {
        // leave current details empty on error
      }
    },
    [apiFetch, bearerToken, cleanBase]
  );

  useEffect(() => {
    return () => {
      if (audioUrlRef.current) {
        URL.revokeObjectURL(audioUrlRef.current);
        audioUrlRef.current = '';
      }
    };
  }, []);

  const refreshAll = useCallback(async () => {
    setLoading(true);
    setErrorMsg('');
    setAuthWarning('');
    saveConnectionPrefs(cleanBase, bearerToken);

    try {
      const h = await apiFetch('/health');
      if (!h.ok || !h.data || typeof h.data !== 'object') {
        throw new Error(
          `Dev voice backend unreachable at ${cleanBase} (HTTP ${h.status}). Start uvicorn on port 8001.`
        );
      }
      setHealth(h.data);

      if (!bearerToken.trim()) {
        setAuthWarning(
          'Enter API_BEARER_TOKEN (from dev_voice_agent/.env) to load status, calls, transcripts, and usage.'
        );
        setVoiceStatus(null);
        setUsageSummary(null);
        setCalls([]);
        return;
      }

      const [stRes, usageRes, callsRes, kbRes, latRes] = await Promise.all([
        apiFetch('/api/voice/status'),
        apiFetch('/api/usage/summary'),
        apiFetch('/api/calls?limit=50'),
        apiFetch('/api/knowledge/documents'),
        apiFetch('/api/latency/summary'),
      ]);

      if (stRes.status === 401 || stRes.status === 503) {
        setAuthWarning(
          typeof stRes.data === 'object' && stRes.data?.detail
            ? stRes.data.detail
            : `Auth rejected (HTTP ${stRes.status}). Check API_BEARER_TOKEN in dev_voice_agent/.env.`
        );
        setVoiceStatus(null);
        setUsageSummary(null);
        setLatencySummary(null);
        setCalls([]);
        return;
      }

      if (stRes.ok) {
        setVoiceStatus(stRes.data);
        setAutoRefresh(true);
      }
      if (usageRes.ok) setUsageSummary(usageRes.data?.summary || null);
      if (latRes.ok) setLatencySummary(latRes.data || null);
      if (kbRes.ok && Array.isArray(kbRes.data?.documents)) {
        setKbDocs(kbRes.data.documents);
      }
      if (callsRes.ok) {
        const list = callsRes.data?.calls || [];
        setCalls(list);
        if (selectedCallId) {
          await loadSelectedCallDetails(selectedCallId);
        } else if (list.length > 0) {
          await loadSelectedCallDetails(list[0].call_id);
        }
      }
    } catch (err) {
      setHealth(null);
      setErrorMsg(err.message || 'Failed to connect to isolated dev voice backend.');
    } finally {
      setLoading(false);
    }
  }, [apiFetch, bearerToken, cleanBase, loadSelectedCallDetails, selectedCallId]);

  useEffect(() => {
    refreshAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!autoRefresh) return;
    const timer = setInterval(() => {
      if (!document.hidden) refreshAll();
    }, 5000);
    return () => clearInterval(timer);
  }, [autoRefresh, refreshAll]);

  const handleSimulateInbound = async () => {
    setIsSimulating(true);
    setSimResponse('');
    setSimStatus('');
    try {
      const formBody = new URLSearchParams({
        CallUUID: simCallUuid.trim() || `inbound-test-${Date.now().toString().slice(-6)}`,
        Direction: 'inbound',
        From: simFrom.trim(),
        To: simTo.trim(),
        CallStatus: 'in-progress',
      }).toString();

      const res = await fetch(`${cleanBase}/api/voice/inbound`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody,
      });
      const text = await res.text();
      setSimStatus(`HTTP ${res.status}`);
      setSimResponse(text);
      await refreshAll();
    } catch (err) {
      setSimStatus('Network Error');
      setSimResponse(err.message || 'Request failed');
    } finally {
      setIsSimulating(false);
    }
  };

  const handleSimulateHangup = async () => {
    setIsSimulating(true);
    setSimResponse('');
    setSimStatus('');
    try {
      const formBody = new URLSearchParams({
        CallUUID: simCallUuid.trim(),
        Direction: 'inbound',
        CallStatus: 'completed',
        HangupCause: 'NORMAL_CLEARING',
        Duration: '12',
      }).toString();

      const res = await fetch(`${cleanBase}/api/voice/hangup`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: formBody,
      });
      const text = await res.text();
      setSimStatus(`HTTP ${res.status}`);
      setSimResponse(text);
      await refreshAll();
    } catch (err) {
      setSimStatus('Network Error');
      setSimResponse(err.message || 'Request failed');
    } finally {
      setIsSimulating(false);
    }
  };

  const handleCheckTransfer = async () => {
    setActionResult('');
    try {
      const res = await apiFetch('/api/voice/transfer', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          call_id: selectedCallId || simCallUuid || 'inbound-test-check',
          target_number: '+910000000001',
        }),
      });
      setActionResult(`Transfer check -> HTTP ${res.status}: ${res.rawText}`);
    } catch (err) {
      setActionResult(`Transfer check failed: ${err.message}`);
    }
  };

  const handleOutboundTestDial = async () => {
    setActionResult('');
    try {
      const res = await apiFetch('/api/voice/outbound', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          to_number: outToNumber.trim(),
          from_number: outFromNumber.trim() || null,
        }),
      });
      setActionResult(`Outbound dial -> HTTP ${res.status}: ${res.rawText}`);
      await refreshAll();
    } catch (err) {
      setActionResult(`Outbound dial failed: ${err.message}`);
    }
  };

  const handleKbUpload = async () => {
    if (!kbFile || !bearerToken.trim()) return;
    setKbUploading(true);
    setKbActionMsg('');
    try {
      const formData = new FormData();
      formData.append('file', kbFile);
      if (kbProject.trim()) formData.append('project_name', kbProject.trim());
      if (kbCategory.trim()) formData.append('category', kbCategory.trim());

      const res = await fetch(`${cleanBase}/api/knowledge/upload`, {
        method: 'POST',
        headers: { Authorization: `Bearer ${bearerToken.trim()}` },
        body: formData,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        setKbActionMsg(`Upload failed (HTTP ${res.status}): ${data?.detail || 'Unknown error'}`);
      } else {
        setKbActionMsg(
          `Indexed "${data.document?.filename}" (v${data.document?.version}, ${data.document?.chunk_count} chunks${data.document?.ocr_used ? ', OCR used' : ''}).`
        );
        setKbFile(null);
        await refreshAll();
      }
    } catch (err) {
      setKbActionMsg(`Upload error: ${err.message}`);
    } finally {
      setKbUploading(false);
    }
  };

  const handleKbSearch = async () => {
    if (!kbSearchQuery.trim() || !bearerToken.trim()) return;
    setKbActionMsg('');
    const res = await apiFetch(
      `/api/knowledge/search?q=${encodeURIComponent(kbSearchQuery.trim())}&top_k=5`
    );
    if (res.ok) {
      setKbSearchResults(res.data);
    } else {
      setKbActionMsg(`Knowledge search failed (HTTP ${res.status}).`);
    }
  };

  const handleKbInspect = async (docId) => {
    const res = await apiFetch(`/api/knowledge/documents/${encodeURIComponent(docId)}`);
    if (res.ok) {
      setKbSelectedDocDetail(res.data);
    }
  };

  const handleKbReprocess = async (docId) => {
    setKbActionMsg('Reprocessing document...');
    const res = await apiFetch(`/api/knowledge/documents/${encodeURIComponent(docId)}/reprocess`, {
      method: 'POST',
    });
    if (res.ok) {
      setKbActionMsg(
        `Reprocessed to v${res.data?.document?.version} (${res.data?.document?.chunk_count} chunks).`
      );
      await refreshAll();
      if (kbSelectedDocDetail?.document?.document_id === docId) {
        await handleKbInspect(docId);
      }
    } else {
      setKbActionMsg(`Reprocess failed (HTTP ${res.status}).`);
    }
  };

  const handleKbToggleActive = async (docId, nextActive) => {
    const res = await apiFetch(`/api/knowledge/documents/${encodeURIComponent(docId)}/toggle`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ active: nextActive }),
    });
    if (res.ok) {
      await refreshAll();
    }
  };

  const handleKbDelete = async (docId) => {
    const res = await apiFetch(`/api/knowledge/documents/${encodeURIComponent(docId)}`, {
      method: 'DELETE',
    });
    if (res.ok) {
      if (kbSelectedDocDetail?.document?.document_id === docId) {
        setKbSelectedDocDetail(null);
      }
      await refreshAll();
    }
  };

  const isHealthy = health?.status === 'healthy';

  return (
    <div className="p-4 space-y-4 overflow-y-auto flex-1 bg-background">
      {/* Header & Safety Isolation Strip */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[#008792] text-white shadow-sm">
            <Bot className="h-5 w-5" />
          </div>
          <div>
            <div className="flex items-center gap-2">
              <h2 className="text-base font-bold tracking-tight text-foreground">
                Isolated Dev Voice Agent Console
              </h2>
              <Badge variant="outline" className="text-[10px] border-[#008792]/40 text-[#008792] bg-[#008792]/10">
                Port 8001 Isolated
              </Badge>
            </div>
            <p className="text-xs text-muted-foreground">
              Mapped strictly to <code className="font-mono text-[11px]">dev_voice_agent</code> (never touches production CRM, production MongoDB, or port 8000).
            </p>
          </div>
        </div>

        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => setShowGuide((v) => !v)}
            className="h-8 text-xs gap-1.5"
          >
            <BookOpen className="w-3.5 h-3.5" />
            <span>{showGuide ? 'Hide Inbound Guide' : 'Show Inbound Guide'}</span>
          </Button>
          <Button
            variant={autoRefresh ? 'default' : 'outline'}
            size="sm"
            onClick={() => setAutoRefresh((v) => !v)}
            className={autoRefresh ? 'h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white' : 'h-8 text-xs'}
          >
            <Activity className="w-3.5 h-3.5 mr-1" />
            {autoRefresh ? 'Auto-Poll: ON (5s)' : 'Auto-Poll: OFF'}
          </Button>
          <Button
            variant="default"
            size="sm"
            onClick={refreshAll}
            disabled={loading}
            className="h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white gap-1.5"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin' : ''}`} />
            <span>Refresh</span>
          </Button>
        </div>
      </div>

      {/* Connection Bar */}
      <Card>
        <CardContent className="p-3 space-y-3">
          <div className="grid grid-cols-1 md:grid-cols-12 gap-2.5 items-end">
            <div className="md:col-span-5 space-y-1">
              <label className="text-[11px] font-medium text-muted-foreground">
                Isolated Backend URL (Vite Proxy <code className="font-mono">/dev-voice-api</code> or <code className="font-mono">http://127.0.0.1:8001</code>)
              </label>
              <Input
                value={baseUrl}
                onChange={(e) => setBaseUrl(e.target.value)}
                placeholder="/dev-voice-api"
                className="h-8 text-xs font-mono"
              />
            </div>

            <div className="md:col-span-5 space-y-1">
              <label className="text-[11px] font-medium text-muted-foreground">
                Dev Bearer Token (<code className="font-mono">API_BEARER_TOKEN</code> from <code className="font-mono">dev_voice_agent/.env</code>)
              </label>
              <div className="relative">
                <Input
                  type={showToken ? 'text' : 'password'}
                  value={bearerToken}
                  onChange={(e) => setBearerToken(e.target.value)}
                  placeholder="Enter dev API_BEARER_TOKEN"
                  className="h-8 text-xs font-mono pr-8"
                />
                <button
                  type="button"
                  onClick={() => setShowToken((v) => !v)}
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
                >
                  {showToken ? <EyeOff className="w-3.5 h-3.5" /> : <Eye className="w-3.5 h-3.5" />}
                </button>
              </div>
            </div>

            <div className="md:col-span-2">
              <Button
                onClick={refreshAll}
                disabled={loading}
                className="w-full h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white"
              >
                Connect
              </Button>
            </div>
          </div>

          {/* Live Status Pills */}
          <div className="flex flex-wrap items-center gap-2 pt-1 text-[11px]">
            <Badge
              variant="outline"
              className={
                isHealthy
                  ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400'
                  : 'border-destructive/40 bg-destructive/10 text-destructive'
              }
            >
              {isHealthy ? (
                <CheckCircle2 className="w-3 h-3 mr-1" />
              ) : (
                <AlertTriangle className="w-3 h-3 mr-1" />
              )}
              Backend: {isHealthy ? `Healthy (${health.environment})` : 'Offline / Unreachable'}
            </Badge>

            {health && (
              <>
                <Badge variant="outline" className="font-mono">
                  <Database className="w-3 h-3 mr-1 text-[#008792]" />
                  DB: {health.database} ({health.mongodb_enabled ? (health.mongodb_connected ? 'Mongo Connected' : 'Mongo Enabled') : 'In-Memory'})
                </Badge>
                <Badge variant="outline">
                  <HardDrive className="w-3 h-3 mr-1" />
                  S3: {health.s3_enabled ? 'ON' : 'OFF'}
                </Badge>
                <Badge variant="outline">
                  <Volume2 className="w-3 h-3 mr-1 text-[#008792]" />
                  Local Recording: {health.local_recording_enabled ? 'ON' : 'OFF'}
                </Badge>
                <Badge variant="outline">
                  Active Calls: {health.active_calls_count ?? 0}
                </Badge>
              </>
            )}

            {voiceStatus && (
              <>
                <Badge variant="outline">
                  <ShieldCheck className="w-3 h-3 mr-1 text-[#008792]" />
                  Webhook Sig: {voiceStatus.webhook_signature_validation ? 'ON' : 'OFF (Local Test)'}
                </Badge>
                <Badge variant="outline">
                  Recording: {voiceStatus.recording_enabled ? 'ON' : 'OFF'}
                </Badge>
                <Badge variant="outline" className="font-mono">
                  Queue: {voiceStatus.event_queue?.processed ?? 0}/{voiceStatus.event_queue?.enqueued ?? 0}
                </Badge>
              </>
            )}
          </div>

          {errorMsg && (
            <div className="rounded-md border border-destructive/30 bg-destructive/10 p-2.5 text-xs text-destructive flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span>{errorMsg}</span>
            </div>
          )}

          {authWarning && (
            <div className="rounded-md border border-amber-500/30 bg-amber-500/10 p-2.5 text-xs text-amber-700 dark:text-amber-300 flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 shrink-0" />
              <span>{authWarning}</span>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Step-by-Step Inbound Call Testing Guide */}
      {showGuide && (
        <Card className="border-[#008792]/30 bg-[#008792]/[0.03]">
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-sm flex items-center gap-2">
              <BookOpen className="w-4 h-4 text-[#008792]" />
              How to Test Inbound Calls (Local Simulation &amp; Real Vobiz Test Number)
            </CardTitle>
            <CardDescription className="text-xs">
              Verify webhook XML first locally, then connect an HTTPS tunnel to a dedicated Vobiz test DID. Never change your live production number.
            </CardDescription>
          </CardHeader>
          <CardContent className="px-4 pb-4 pt-0 grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs">
            <div className="space-y-2 rounded-md border bg-card p-3">
              <div className="font-semibold text-foreground flex items-center gap-1.5">
                <Terminal className="w-3.5 h-3.5 text-[#008792]" />
                Phase A: Start Isolated Backend &amp; Local Webhook Test
              </div>
              <ol className="list-decimal list-inside space-y-1 text-muted-foreground">
                <li>
                  In <code className="font-mono">dev_voice_agent/.env</code> set{' '}
                  <code className="font-mono">PORT=8001</code>, <code className="font-mono">APP_ENV=testing</code>,{' '}
                  <code className="font-mono">VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=false</code>,{' '}
                  <code className="font-mono">API_BEARER_TOKEN=&lt;your-token&gt;</code>.
                </li>
                <li>
                  Run: <code className="font-mono bg-muted px-1 py-0.5 rounded">.\.venv\Scripts\python.exe -m uvicorn app.main:create_dev_server_app --factory --host 127.0.0.1 --port 8001 --workers 1</code>
                </li>
                <li>
                  Enter the same <code className="font-mono">API_BEARER_TOKEN</code> above and click <strong>Connect</strong>.
                </li>
                <li>
                  Use the <strong>Inbound Webhook Simulator</strong> card below to verify HTTP <code className="font-mono">200</code> + Vobiz <code className="font-mono">&lt;Stream&gt;</code> XML and verify the call appears in <strong>Recent Calls</strong>.
                </li>
              </ol>
            </div>

            <div className="space-y-2 rounded-md border bg-card p-3">
              <div className="font-semibold text-foreground flex items-center gap-1.5">
                <PhoneIncoming className="w-3.5 h-3.5 text-[#008792]" />
                Phase B: Live Inbound Call via Dedicated Vobiz Test Number
              </div>
              <ol className="list-decimal list-inside space-y-1 text-muted-foreground">
                <li>
                  Expose port <code className="font-mono">8001</code> over HTTPS/WSS (e.g., <code className="font-mono">cloudflared tunnel --url http://127.0.0.1:8001</code> or <code className="font-mono">ngrok http 8001</code>).
                </li>
                <li>
                  In <code className="font-mono">dev_voice_agent/.env</code> set <code className="font-mono">APP_ENV=development</code>,{' '}
                  <code className="font-mono">PUBLIC_URL=https://&lt;tunnel-domain&gt;</code>,{' '}
                  <code className="font-mono">VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=true</code>, plus real <code className="font-mono">VOBIZ_*</code> and <code className="font-mono">SARVAM_*</code> keys.
                </li>
                <li>
                  Run <code className="font-mono bg-muted px-1 py-0.5 rounded">python -m app.config_check --env-file .env --strict</code> to confirm <code className="font-mono">ready_for_live_dev_calls=True</code>.
                </li>
                <li>
                  In Vobiz Dashboard, set your <strong>dedicated test number</strong> Answer URL (<code className="font-mono">POST</code>) to{' '}
                  <code className="font-mono">https://&lt;tunnel-domain&gt;/api/voice/inbound</code> and Hangup URL to{' '}
                  <code className="font-mono">https://&lt;tunnel-domain&gt;/api/voice/hangup</code>, then dial the test number and inspect transcripts &amp; cost here.
                </li>
              </ol>
            </div>
          </CardContent>
        </Card>
      )}

      {/* Providers & Usage Summary */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-4">
        <Card>
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
              Active Modular Providers
            </CardTitle>
          </CardHeader>
          <CardContent className="px-4 pb-3 pt-0 grid grid-cols-2 gap-2 text-xs">
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">Telephony</div>
              <div className="font-semibold font-mono">{voiceStatus?.providers?.telephony || '— (Connect Token)'}</div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">STT (ASR)</div>
              <div className="font-semibold font-mono">{voiceStatus?.providers?.stt || '— (Connect Token)'}</div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">TTS</div>
              <div className="font-semibold font-mono">{voiceStatus?.providers?.tts || '— (Connect Token)'}</div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">LLM / CRM</div>
              <div className="font-semibold font-mono">
                {voiceStatus?.providers ? `${voiceStatus.providers.llm} / ${voiceStatus.providers.crm}` : '— (Connect Token)'}
              </div>
            </div>
          </CardContent>
        </Card>

        <Card className="lg:col-span-2">
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
              <Coins className="w-3.5 h-3.5 text-[#008792]" />
              Dev Usage &amp; Estimated Cost Summary
            </CardTitle>
          </CardHeader>
          <CardContent className="px-4 pb-3 pt-0 grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">Total Calls</div>
              <div className="text-base font-bold font-mono">{usageSummary?.total_calls ?? 0}</div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">Successful Leads</div>
              <div className="text-base font-bold font-mono text-emerald-600 dark:text-emerald-400">
                {usageSummary?.successful_leads ?? 0}
              </div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">Total Minutes</div>
              <div className="text-base font-bold font-mono">
                {Number(usageSummary?.total_minutes || 0).toFixed(2)}m
              </div>
            </div>
            <div className="rounded border p-2">
              <div className="text-[10px] text-muted-foreground">Estimated Cost</div>
              <div className="text-base font-bold font-mono">
                {fmtCurrency(usageSummary?.total_estimated_cost, usageSummary?.currency || 'INR')}
              </div>
            </div>
          </CardContent>
        </Card>
      </div>

      {/* Real-Time Voice Latency Telemetry (p50 / p95 / p99) */}
      <Card>
        <CardHeader className="py-3 px-4 flex flex-row items-center justify-between space-y-0">
          <CardTitle className="text-xs font-semibold uppercase tracking-wider text-muted-foreground flex items-center gap-1.5">
            <Activity className="w-3.5 h-3.5 text-[#008792]" />
            Real-Time Voice Latency Telemetry (p50 / p95 / p99)
          </CardTitle>
          <span className="text-[11px] font-mono text-muted-foreground">
            {latencySummary ? `${latencySummary.calls_with_latency ?? 0} calls · ${latencySummary.total_turns ?? 0} turns` : 'No turns measured yet'}
          </span>
        </CardHeader>
        <CardContent className="px-4 pb-3 pt-0 grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2 text-xs">
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">TTFAB p50</div>
            <div className="text-base font-bold font-mono text-[#008792]">
              {latencySummary?.percentiles?.ttfab_ms?.p50 != null ? `${latencySummary.percentiles.ttfab_ms.p50} ms` : '—'}
            </div>
          </div>
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">TTFAB p95 / p99</div>
            <div className="text-sm font-bold font-mono">
              {latencySummary?.percentiles?.ttfab_ms?.p95 != null
                ? `${latencySummary.percentiles.ttfab_ms.p95} / ${latencySummary.percentiles.ttfab_ms.p99} ms`
                : '—'}
            </div>
          </div>
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">Gemini TTFT p50</div>
            <div className="text-sm font-bold font-mono">
              {latencySummary?.percentiles?.gemini_ttft_ms?.p50 != null ? `${latencySummary.percentiles.gemini_ttft_ms.p50} ms` : '—'}
            </div>
          </div>
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">TTS TTFA p50</div>
            <div className="text-sm font-bold font-mono">
              {latencySummary?.percentiles?.tts_ttfa_ms?.p50 != null ? `${latencySummary.percentiles.tts_ttfa_ms.p50} ms` : '—'}
            </div>
          </div>
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">RAG p50 / Cache</div>
            <div className="text-sm font-bold font-mono">
              {latencySummary?.percentiles?.rag_ms?.p50 != null
                ? `${latencySummary.percentiles.rag_ms.p50} ms · ${Math.round((latencySummary.rag_cache_hit_rate || 0) * 100)}%`
                : '—'}
            </div>
          </div>
          <div className="rounded border p-2">
            <div className="text-[10px] text-muted-foreground">Internal Overhead p50</div>
            <div className="text-sm font-bold font-mono">
              {latencySummary?.percentiles?.internal_app_ms?.p50 != null ? `${latencySummary.percentiles.internal_app_ms.p50} ms` : '—'}
            </div>
          </div>
        </CardContent>
      </Card>

      {/* Inbound Simulator + Outbound / Transfer Test */}
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
        <Card>
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-sm flex items-center gap-1.5">
              <PhoneIncoming className="w-4 h-4 text-[#008792]" />
              Inbound Webhook Simulator (<code className="font-mono text-xs">/api/voice/inbound</code>)
            </CardTitle>
            <CardDescription className="text-xs">
              Tests Vobiz XML generation &amp; <code className="font-mono">call_start</code> tracking (requires <code className="font-mono">VOBIZ_WEBHOOK_VALIDATE_SIGNATURE=false</code> in local testing).
            </CardDescription>
          </CardHeader>
          <CardContent className="px-4 pb-4 pt-0 space-y-2.5">
            <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
              <div className="space-y-1">
                <label className="text-[10px] text-muted-foreground">CallUUID</label>
                <Input value={simCallUuid} onChange={(e) => setSimCallUuid(e.target.value)} className="h-8 text-xs font-mono" />
              </div>
              <div className="space-y-1">
                <label className="text-[10px] text-muted-foreground">Caller (From)</label>
                <Input value={simFrom} onChange={(e) => setSimFrom(e.target.value)} className="h-8 text-xs font-mono" />
              </div>
              <div className="space-y-1">
                <label className="text-[10px] text-muted-foreground">Test DID (To)</label>
                <Input value={simTo} onChange={(e) => setSimTo(e.target.value)} className="h-8 text-xs font-mono" />
              </div>
            </div>

            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                onClick={handleSimulateInbound}
                disabled={isSimulating}
                className="h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white"
              >
                <PhoneIncoming className="w-3.5 h-3.5 mr-1" />
                Simulate Inbound Answer XML
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={handleSimulateHangup}
                disabled={isSimulating}
                className="h-8 text-xs"
              >
                <PhoneOff className="w-3.5 h-3.5 mr-1" />
                Simulate Hangup
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => setSimCallUuid(`inbound-test-${Date.now().toString().slice(-6)}`)}
                className="h-8 text-xs"
              >
                New UUID
              </Button>
            </div>

            {simResponse && (
              <div className="rounded border bg-muted/50 p-2 text-[11px] font-mono space-y-1">
                <div className="font-semibold text-foreground">Response: {simStatus}</div>
                <pre className="whitespace-pre-wrap break-all text-muted-foreground max-h-36 overflow-y-auto">
                  {simResponse}
                </pre>
              </div>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-sm flex items-center gap-1.5">
              <PhoneOutgoing className="w-4 h-4 text-[#008792]" />
              Outbound Dial &amp; Safe Transfer Guard
            </CardTitle>
            <CardDescription className="text-xs">
              Initiates outbound call only to authorized test numbers when real Vobiz keys + <code className="font-mono">https://</code> <code className="font-mono">PUBLIC_URL</code> are configured.
            </CardDescription>
          </CardHeader>
          <CardContent className="px-4 pb-4 pt-0 space-y-2.5">
            <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              <div className="space-y-1">
                <label className="text-[10px] text-muted-foreground">Target Number (E.164)</label>
                <Input value={outToNumber} onChange={(e) => setOutToNumber(e.target.value)} className="h-8 text-xs font-mono" />
              </div>
              <div className="space-y-1">
                <label className="text-[10px] text-muted-foreground">Caller ID Override (Optional)</label>
                <Input value={outFromNumber} onChange={(e) => setOutFromNumber(e.target.value)} placeholder="Defaults to VOBIZ_PHONE_NUMBER" className="h-8 text-xs font-mono" />
              </div>
            </div>

            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                onClick={handleOutboundTestDial}
                disabled={!bearerToken.trim()}
                className="h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white"
              >
                <PhoneOutgoing className="w-3.5 h-3.5 mr-1" />
                Dial Test Outbound
              </Button>
              <Button
                size="sm"
                variant="outline"
                onClick={handleCheckTransfer}
                disabled={!bearerToken.trim()}
                className="h-8 text-xs"
              >
                <Ban className="w-3.5 h-3.5 mr-1" />
                Verify Transfer Guard (501)
              </Button>
            </div>

            {actionResult && (
              <div className="rounded border bg-muted/50 p-2 text-[11px] font-mono break-all text-muted-foreground">
                {actionResult}
              </div>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Calls List & Call Inspector */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
        <Card className="lg:col-span-5">
          <CardHeader className="py-3 px-4 flex flex-row items-center justify-between">
            <div>
              <CardTitle className="text-sm">Dev Voice Call Records ({calls.length})</CardTitle>
              <CardDescription className="text-xs">Select a call to inspect transcript, CRM tools &amp; cost</CardDescription>
            </div>
          </CardHeader>
          <CardContent className="px-3 pb-3 pt-0 max-h-96 overflow-y-auto space-y-1.5">
            {calls.length === 0 ? (
              <div className="text-xs text-muted-foreground py-8 text-center border border-dashed rounded-md">
                No dev calls recorded yet. Simulate an inbound webhook or connect a test call.
              </div>
            ) : (
              calls.map((c) => {
                const isSelected = c.call_id === selectedCallId;
                return (
                  <button
                    key={c.call_id}
                    type="button"
                    onClick={() => loadSelectedCallDetails(c.call_id)}
                    className={`w-full text-left rounded-md border p-2.5 transition-colors cursor-pointer ${
                      isSelected
                        ? 'border-[#008792] bg-[#008792]/10'
                        : 'border-border hover:bg-muted/50'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-xs font-semibold truncate">{c.call_id}</span>
                      <div className="flex items-center gap-1 shrink-0">
                        <Badge variant="outline" className="text-[10px]">
                          {c.direction}
                        </Badge>
                        <Badge variant="secondary" className="text-[10px]">
                          {c.disposition || c.status}
                        </Badge>
                      </div>
                    </div>
                    <div className="flex items-center justify-between text-[11px] text-muted-foreground mt-1">
                      <span>{maskPhoneClient(c.caller_phone)}</span>
                      <span>
                        lang={c.preferred_language} · {Number(c.duration_seconds || 0).toFixed(1)}s
                      </span>
                    </div>
                  </button>
                );
              })
            )}
          </CardContent>
        </Card>

        <Card className="lg:col-span-7">
          <CardHeader className="py-3 px-4">
            <CardTitle className="text-sm flex items-center gap-1.5">
              <FileText className="w-4 h-4 text-[#008792]" />
              Call Inspector {selectedCallId ? `— ${selectedCallId}` : ''}
            </CardTitle>
          </CardHeader>
          <CardContent className="px-4 pb-4 pt-0 space-y-4">
            {!callDetail ? (
              <div className="text-xs text-muted-foreground py-8 text-center border border-dashed rounded-md">
                Select a call on the left to inspect transcript turns, tool events, cost breakdown, and recording metadata.
              </div>
            ) : (
              <>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
                  <div className="rounded border p-2">
                    <div className="text-[10px] text-muted-foreground">Status / Disposition</div>
                    <div className="font-semibold">
                      {callDetail.call?.status} ({callDetail.call?.disposition || '—'})
                    </div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-[10px] text-muted-foreground">Lead ID</div>
                    <div className="font-semibold font-mono">{callDetail.call?.lead_id || 'None'}</div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-[10px] text-muted-foreground">Started At</div>
                    <div className="font-medium text-[11px]">{fmtTime(callDetail.call?.started_at)}</div>
                  </div>
                  <div className="rounded border p-2">
                    <div className="text-[10px] text-muted-foreground">Estimated Call Cost</div>
                    <div className="font-semibold font-mono">
                      {callDetail.usage
                        ? fmtCurrency(callDetail.usage.total_estimated_cost, callDetail.usage.currency)
                        : '—'}
                    </div>
                  </div>
                </div>

                {/* Enterprise Sales Qualification & Call Summary */}
                {callDetail.call?.metadata?.call_summary && (
                  <div className="rounded-md border border-[#008792]/30 bg-[#008792]/[0.04] p-2.5 space-y-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-foreground">
                        AI Sales Summary &amp; Qualification
                      </span>
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge variant="outline" className="text-[10px] uppercase">
                          Temp: {callDetail.call.metadata.call_summary.lead_temperature || 'unknown'}
                        </Badge>
                        <Badge variant="outline" className="text-[10px]">
                          Intent: {callDetail.call.metadata.call_summary.primary_intent || 'general'}
                        </Badge>
                        {callDetail.call.metadata.call_summary.sales_escalation?.requested && (
                          <Badge variant="destructive" className="text-[10px]">
                            Escalated
                          </Badge>
                        )}
                      </div>
                    </div>
                    <div className="text-[11px] text-muted-foreground">
                      {callDetail.call.metadata.call_summary.summary}
                    </div>
                    <div className="grid grid-cols-2 sm:grid-cols-3 gap-1.5 text-[11px] font-mono text-muted-foreground">
                      <div>Site Visit: {callDetail.call.metadata.call_summary.site_visit_status}</div>
                      <div>Callback: {callDetail.call.metadata.call_summary.callback_status}</div>
                      <div>Outcome: {callDetail.call.metadata.call_summary.call_outcome}</div>
                    </div>
                  </div>
                )}

                {/* Per-Call Turn Latency Breakdown */}
                {callDetail.call?.metadata?.latency_metrics && (
                  <div className="rounded-md border p-2.5 space-y-2 text-xs">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-semibold text-foreground flex items-center gap-1.5">
                        <Activity className="w-3.5 h-3.5 text-[#008792]" />
                        Turn Latency Breakdown ({callDetail.call.metadata.latency_metrics.turn_count ?? 0} turns)
                      </span>
                      <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px]">
                        {callDetail.call.metadata.latency_metrics.percentiles?.ttfab_ms && (
                          <Badge variant="outline">
                            TTFAB p50: {callDetail.call.metadata.latency_metrics.percentiles.ttfab_ms.p50}ms · p95:{' '}
                            {callDetail.call.metadata.latency_metrics.percentiles.ttfab_ms.p95}ms
                          </Badge>
                        )}
                      </div>
                    </div>
                    {Array.isArray(callDetail.call.metadata.latency_metrics.turns) &&
                      callDetail.call.metadata.latency_metrics.turns.length > 0 && (
                        <div className="overflow-x-auto">
                          <table className="w-full text-[11px] font-mono border-collapse">
                            <thead>
                              <tr className="border-b text-muted-foreground text-left">
                                <th className="py-1 pr-2">#</th>
                                <th className="py-1 pr-2">STT</th>
                                <th className="py-1 pr-2">RAG</th>
                                <th className="py-1 pr-2">CRM</th>
                                <th className="py-1 pr-2">LLM TTFT</th>
                                <th className="py-1 pr-2">TTS TTFA</th>
                                <th className="py-1 pr-2">App</th>
                                <th className="py-1">TTFAB</th>
                              </tr>
                            </thead>
                            <tbody>
                              {callDetail.call.metadata.latency_metrics.turns.map((t) => (
                                <tr key={t.turn_index} className="border-b last:border-b-0">
                                  <td className="py-1 pr-2">{t.turn_index}</td>
                                  <td className="py-1 pr-2">{t.stt_finalization_ms ?? '—'}ms</td>
                                  <td className="py-1 pr-2">
                                    {t.rag_ms ?? 0}ms{t.rag_speculative_hit ? ' ⚡' : t.rag_cache_hit ? ' ✓' : ''}
                                  </td>
                                  <td className="py-1 pr-2">{t.crm_ms != null ? `${t.crm_ms}ms` : '—'}</td>
                                  <td className="py-1 pr-2">{t.gemini_ttft_ms != null ? `${t.gemini_ttft_ms}ms` : '—'}</td>
                                  <td className="py-1 pr-2">{t.tts_ttfa_ms != null ? `${t.tts_ttfa_ms}ms` : '—'}</td>
                                  <td className="py-1 pr-2">{t.internal_app_ms != null ? `${t.internal_app_ms}ms` : '—'}</td>
                                  <td className="py-1 font-semibold text-[#008792]">
                                    {t.ttfab_ms != null ? `${t.ttfab_ms}ms` : '—'}
                                  </td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                  </div>
                )}

                <Separator />

                {/* Transcript */}
                <div className="space-y-2">
                  <div className="text-xs font-semibold">Transcript Turns ({callTranscript.length})</div>
                  {callTranscript.length === 0 ? (
                    <div className="text-xs text-muted-foreground">No transcript turns recorded for this call.</div>
                  ) : (
                    <div className="space-y-1.5 max-h-48 overflow-y-auto pr-1">
                      {callTranscript.map((turn, idx) => (
                        <div
                          key={turn.turn_id || idx}
                          className={`rounded-md p-2 text-xs border ${
                            turn.role === 'agent'
                              ? 'bg-[#008792]/10 border-[#008792]/30'
                              : 'bg-muted/40 border-border'
                          }`}
                        >
                          <div className="flex items-center justify-between text-[10px] text-muted-foreground mb-0.5">
                            <span className="font-semibold uppercase text-foreground">
                              {turn.role === 'agent' ? 'Ananya (AI)' : 'Caller'}
                            </span>
                            <span>{turn.language || '—'}</span>
                          </div>
                          <div>{turn.text}</div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>

                {/* CRM Tool Events & Recording Metadata */}
                <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs">
                  <div className="rounded border p-2.5 space-y-1.5">
                    <div className="font-semibold flex items-center gap-1">
                      <Wrench className="w-3.5 h-3.5 text-[#008792]" />
                      CRM Tool Events ({callDetail.tool_events?.length || 0})
                    </div>
                    {(!callDetail.tool_events || callDetail.tool_events.length === 0) ? (
                      <div className="text-muted-foreground text-[11px]">No tool events recorded.</div>
                    ) : (
                      <div className="space-y-1 max-h-28 overflow-y-auto">
                        {callDetail.tool_events.map((ev) => {
                          const isOk = Boolean(ev.ok ?? ev.success);
                          const isUnavailable =
                            !isOk &&
                            (ev.payload?.status === 'unavailable' ||
                              ev.payload?.live_inventory_verified === false ||
                              ev.payload?.unavailable);
                          const statusLabel = isOk
                            ? 'OK'
                            : isUnavailable
                              ? 'INFO (Live CRM Off)'
                              : 'ERR';
                          return (
                            <div
                              key={ev.event_id}
                              className={`rounded px-2 py-1 font-mono text-[10px] ${
                                isOk
                                  ? 'bg-muted/50 text-foreground'
                                  : isUnavailable
                                    ? 'bg-amber-500/10 text-amber-700 dark:text-amber-300'
                                    : 'bg-destructive/10 text-destructive'
                              }`}
                            >
                              {ev.tool_name} — {statusLabel}
                            </div>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  <div className="rounded border p-2.5 space-y-2">
                    <div className="font-semibold flex items-center gap-1">
                      <Volume2 className="w-3.5 h-3.5 text-[#008792]" />
                      Call Audio &amp; Recording Metadata
                    </div>
                    {audioBlobUrl && (
                      <div className="space-y-1.5">
                        <audio
                          key={audioBlobUrl}
                          controls
                          preload="metadata"
                          src={audioBlobUrl}
                          onError={() => setAudioError('Browser audio player could not decode this WAV.')}
                          className="w-full h-9"
                        />
                        <div className="flex items-center justify-between gap-2">
                          <a
                            href={audioBlobUrl}
                            download={`${selectedCallId || 'call'}.wav`}
                            className="inline-flex items-center gap-1 text-[11px] font-medium text-[#008792] hover:underline"
                          >
                            <Download className="w-3 h-3" />
                            Download Call WAV
                          </a>
                          <button
                            type="button"
                            onClick={() => {
                              loadedAudioKeyRef.current = '';
                              loadSelectedCallDetails(selectedCallId);
                            }}
                            className="text-[11px] text-muted-foreground hover:text-foreground underline"
                          >
                            Reload Audio
                          </button>
                        </div>
                      </div>
                    )}
                    {audioError && (
                      <div className="text-[11px] text-destructive">{audioError}</div>
                    )}
                    {!callRecording ? (
                      <div className="text-muted-foreground text-[11px]">
                        No recording saved yet for this call (enable <code className="font-mono">LOCAL_RECORDING_ENABLED=true</code> in <code className="font-mono">dev_voice_agent/.env</code> for local playback).
                      </div>
                    ) : (
                      <div className="text-[11px] font-mono space-y-0.5 text-muted-foreground">
                        <div>Status: {callRecording.upload_status}</div>
                        <div>Bucket: {callRecording.bucket} ({callRecording.sse_algorithm})</div>
                        <div>Size: {callRecording.size_bytes} bytes · {Number(callRecording.duration_seconds || 0).toFixed(1)}s</div>
                        <div className="truncate">Key: {callRecording.object_key}</div>
                        {!audioBlobUrl && localAudioAvailable && (
                          <div className="text-amber-600">Loading audio player...</div>
                        )}
                      </div>
                    )}
                  </div>
                </div>
              </>
            )}
          </CardContent>
        </Card>
      </div>

      {/* Enterprise Knowledge Base Management (PDF, DOCX, DOC, TXT, MD, CSV, XLSX) */}
      <Card>
        <CardHeader className="py-3 px-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm flex items-center gap-1.5">
                <Layers className="w-4 h-4 text-[#008792]" />
                Enterprise Knowledge Base Management ({kbDocs.length} docs)
              </CardTitle>
              <CardDescription className="text-xs">
                Upload PDF (including scanned OCR), DOCX, DOC, TXT, Markdown, CSV, or XLSX brochures/FAQs for live RAG retrieval during calls. Live CRM always overrides static documents for price &amp; availability.
              </CardDescription>
            </div>
          </div>
        </CardHeader>
        <CardContent className="px-4 pb-4 pt-0 space-y-4">
          {/* Upload Bar */}
          <div className="grid grid-cols-1 md:grid-cols-12 gap-2 items-end rounded-md border p-3 bg-muted/20">
            <div className="md:col-span-4 space-y-1">
              <label className="text-[11px] font-medium text-muted-foreground">
                Document File (.pdf, .docx, .doc, .txt, .md, .csv, .xlsx)
              </label>
              <Input
                type="file"
                accept=".pdf,.docx,.doc,.txt,.md,.csv,.xlsx"
                onChange={(e) => setKbFile(e.target.files?.[0] || null)}
                className="h-8 text-xs file:mr-2 file:text-xs"
              />
            </div>
            <div className="md:col-span-3 space-y-1">
              <label className="text-[11px] font-medium text-muted-foreground">
                Project Name (optional)
              </label>
              <Input
                value={kbProject}
                onChange={(e) => setKbProject(e.target.value)}
                placeholder="Vibhava / Ameya / Thota Bangla"
                className="h-8 text-xs"
              />
            </div>
            <div className="md:col-span-3 space-y-1">
              <label className="text-[11px] font-medium text-muted-foreground">
                Category (optional)
              </label>
              <Input
                value={kbCategory}
                onChange={(e) => setKbCategory(e.target.value)}
                placeholder="brochure / pricing / approvals / faq"
                className="h-8 text-xs"
              />
            </div>
            <div className="md:col-span-2">
              <Button
                size="sm"
                onClick={handleKbUpload}
                disabled={!kbFile || kbUploading || !bearerToken.trim()}
                className="w-full h-8 text-xs bg-[#008792] hover:bg-[#007680] text-white gap-1"
              >
                <Upload className="w-3.5 h-3.5" />
                {kbUploading ? 'Indexing...' : 'Upload & Index'}
              </Button>
            </div>
          </div>

          {kbActionMsg && (
            <div className="rounded border bg-muted/40 px-3 py-2 text-xs text-foreground">
              {kbActionMsg}
            </div>
          )}

          {/* Semantic Search Box */}
          <div className="flex flex-wrap gap-2">
            <Input
              value={kbSearchQuery}
              onChange={(e) => setKbSearchQuery(e.target.value)}
              placeholder="Search indexed knowledge (e.g. 'Vibhava distance from RRR', 'ICICI loan CIBIL', 'Thota Bangla SFT')..."
              className="h-8 text-xs flex-1 min-w-[220px]"
            />
            <Button
              size="sm"
              variant="outline"
              onClick={handleKbSearch}
              disabled={!kbSearchQuery.trim() || !bearerToken.trim()}
              className="h-8 text-xs gap-1"
            >
              <Search className="w-3.5 h-3.5" />
              Test RAG Search
            </Button>
          </div>

          {kbSearchResults && (
            <div className="rounded-md border p-2.5 space-y-2 bg-muted/20 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-semibold">
                  Search Matches ({kbSearchResults.hits?.length || 0})
                </span>
                {kbSearchResults.has_conflict && (
                  <Badge variant="destructive" className="text-[10px]">
                    Conflict Detected
                  </Badge>
                )}
              </div>
              {kbSearchResults.conflict_note && (
                <div className="text-[11px] text-amber-600">{kbSearchResults.conflict_note}</div>
              )}
              {(!kbSearchResults.hits || kbSearchResults.hits.length === 0) ? (
                <div className="text-[11px] text-muted-foreground">No matching chunks found in active documents.</div>
              ) : (
                <div className="space-y-1.5 max-h-48 overflow-y-auto">
                  {kbSearchResults.hits.map((hit) => (
                    <div key={hit.chunk_id} className="rounded border bg-background p-2 space-y-1">
                      <div className="flex flex-wrap items-center justify-between gap-1 text-[10px] font-mono text-muted-foreground">
                        <span>
                          {hit.document_name} v{hit.document_version}
                          {hit.page_number ? ` · p.${hit.page_number}` : ''} · {hit.project_name}/{hit.category}
                        </span>
                        <span>score={Number(hit.score).toFixed(3)}</span>
                      </div>
                      <div className="text-[11px] whitespace-pre-wrap">{hit.text}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* Documents List + Chunk Inspector */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-3">
            <div className="lg:col-span-7 space-y-2 max-h-80 overflow-y-auto">
              {kbDocs.length === 0 ? (
                <div className="text-xs text-muted-foreground py-6 text-center border border-dashed rounded-md">
                  No documents uploaded yet. Upload your Vibhava / Swargaseema brochures, price sheets, or FAQs above.
                </div>
              ) : (
                kbDocs.map((doc) => (
                  <div
                    key={doc.document_id}
                    className={`rounded-md border p-2.5 text-xs space-y-1.5 ${
                      doc.active ? 'border-border' : 'border-dashed opacity-65'
                    }`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="font-semibold truncate flex items-center gap-1.5">
                        <span>{doc.filename}</span>
                        <Badge variant="outline" className="text-[10px] font-mono">
                          v{doc.version}
                        </Badge>
                        {doc.ocr_used && (
                          <Badge variant="secondary" className="text-[10px]">
                            OCR
                          </Badge>
                        )}
                      </div>
                      <div className="flex items-center gap-1">
                        <Badge
                          variant={doc.status === 'indexed' ? 'outline' : 'destructive'}
                          className="text-[10px]"
                        >
                          {doc.status}
                        </Badge>
                        <Badge variant="outline" className="text-[10px]">
                          {doc.active ? 'Active' : 'Inactive'}
                        </Badge>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center justify-between text-[11px] text-muted-foreground">
                      <span>
                        {doc.project_name} · {doc.category} · {doc.chunk_count} chunks ·{' '}
                        {doc.page_count} pg(s)
                      </span>
                      <span>{fmtTime(doc.processed_at || doc.created_at)}</span>
                    </div>
                    {doc.error && (
                      <div className="text-[11px] text-destructive font-mono">{doc.error}</div>
                    )}
                    <div className="flex flex-wrap items-center gap-1.5 pt-1">
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => handleKbInspect(doc.document_id)}
                        className="h-6 px-2 text-[10px]"
                      >
                        View Chunks
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => handleKbReprocess(doc.document_id)}
                        className="h-6 px-2 text-[10px]"
                      >
                        Reprocess
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => handleKbToggleActive(doc.document_id, !doc.active)}
                        className="h-6 px-2 text-[10px] gap-1"
                      >
                        <Power className="w-3 h-3" />
                        {doc.active ? 'Deactivate' : 'Activate'}
                      </Button>
                      <Button
                        size="sm"
                        variant="outline"
                        onClick={() => handleKbDelete(doc.document_id)}
                        className="h-6 px-2 text-[10px] text-destructive hover:text-destructive gap-1"
                      >
                        <Trash2 className="w-3 h-3" />
                        Delete
                      </Button>
                    </div>
                  </div>
                ))
              )}
            </div>

            <div className="lg:col-span-5 rounded-md border p-2.5 text-xs space-y-2 max-h-80 overflow-y-auto">
              <div className="font-semibold">
                {kbSelectedDocDetail
                  ? `Chunks — ${kbSelectedDocDetail.document?.filename} (v${kbSelectedDocDetail.document?.version})`
                  : 'Document Chunks & Text Preview'}
              </div>
              {!kbSelectedDocDetail ? (
                <div className="text-muted-foreground text-[11px]">
                  Click "View Chunks" on any uploaded document to inspect extracted text and indexed chunks.
                </div>
              ) : (
                <div className="space-y-2">
                  {(kbSelectedDocDetail.chunks || []).map((c) => (
                    <div key={c.chunk_id} className="rounded border bg-muted/30 p-2 space-y-0.5">
                      <div className="font-mono text-[10px] text-muted-foreground">
                        {c.chunk_id} {c.page_number ? `· p.${c.page_number}` : ''} · {c.embedding_mode}
                      </div>
                      <div className="text-[11px] whitespace-pre-wrap">{c.text}</div>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        </CardContent>
      </Card>
    </div>
  );
}
