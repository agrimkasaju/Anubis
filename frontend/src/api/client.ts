import { getAuthHeaders, getStoredToken } from '../utils/auth';
import {
  JobPendingResponse,
  PipelineStatus,
  StockData,
  SearchResult,
  JobHistoryResponse,
  JobContactsResponse,
  SimplifyUploadResult,
  SimplifyStatus,
  AssistantCapabilitiesResponse,
  AssistantChatResponse,
  AssistantTaskResponse,
  AssistantAction,
  AssistantPersona,
  NoiroHealthStatus,
  FlightTrackerItem,
  FlightPollStatus,
} from '../types/orion';

export async function fetchPendingJob(): Promise<JobPendingResponse> {
  const token = getStoredToken();
  const url = token ? `/api/job/pending?token=${encodeURIComponent(token)}` : '/api/job/pending';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) {
    if (res.status === 401) throw new Error('Unauthorized');
    throw new Error(`Failed to fetch pending job: ${res.statusText}`);
  }
  return res.json();
}

export async function resolveJob(approved: boolean): Promise<{
  status: string;
  approved: boolean;
  message: string;
  simplify_upload?: SimplifyUploadResult;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/resolve?token=${encodeURIComponent(token)}` : '/api/job/resolve';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ approved }),
  });
  if (!res.ok) throw new Error(`Failed to resolve job: ${res.statusText}`);
  return res.json();
}

export async function saveJobCopy(): Promise<{
  status: string;
  saved_copy: boolean;
  files?: Record<string, unknown>;
  message: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/save_copy?token=${encodeURIComponent(token)}` : '/api/job/save_copy';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({}),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data?.error || `Failed to save copy: ${res.statusText}`);
  }
  return data;
}

export async function submitJobLocation(payload: {
  location?: string;
  description?: string;
  skipped?: boolean;
}): Promise<{ status: string; location?: string; skipped?: boolean }> {
  const token = getStoredToken();
  const url = token ? `/api/job/location?token=${encodeURIComponent(token)}` : '/api/job/location';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`Failed to submit job location: ${res.statusText}`);
  return res.json();
}

export async function selectCandidate(jobKey: string | number): Promise<{ status: string; candidate?: any }> {
  const token = getStoredToken();
  const url = token ? `/api/job/select?token=${encodeURIComponent(token)}` : '/api/job/select';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ job_key: jobKey }),
  });
  if (!res.ok) throw new Error(`Failed to select candidate: ${res.statusText}`);
  return res.json();
}

export async function skipCandidate(jobKey: string): Promise<{ status: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/skip?token=${encodeURIComponent(token)}` : '/api/job/skip';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ job_key: jobKey }),
  });
  if (!res.ok) throw new Error(`Failed to skip candidate: ${res.statusText}`);
  return res.json();
}

export async function applyCandidate(jobKey: string): Promise<{ status: string; job_key?: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/apply?token=${encodeURIComponent(token)}` : '/api/job/apply';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ job_key: jobKey }),
  });
  if (!res.ok) throw new Error(`Failed to mark job applied: ${res.statusText}`);
  return res.json();
}

export async function skipAllCandidates(): Promise<{ status: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/skip?token=${encodeURIComponent(token)}` : '/api/job/skip';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ skip_all: true }),
  });
  if (!res.ok) throw new Error(`Failed to skip batch: ${res.statusText}`);
  return res.json();
}

export async function fetchPipelineStatus(): Promise<PipelineStatus> {
  const token = getStoredToken();
  const url = token ? `/api/job/status?token=${encodeURIComponent(token)}` : '/api/job/status';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Pipeline status error: ${res.statusText}`);
  return res.json();
}

export async function startPipeline(payload: {
  mode: 'scrape' | 'manual';
  seasons?: string;
  locations?: string;
  roles?: string;
  url?: string;
  company?: string;
  title?: string;
  location?: string;
  description?: string;
}): Promise<{ status: string; pid?: number; message?: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/start?token=${encodeURIComponent(token)}` : '/api/job/start';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(payload),
  });
  if (!res.ok) throw new Error(`Failed to start pipeline: ${res.statusText}`);
  return res.json();
}

export async function stopPipeline(): Promise<{ status: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/stop?token=${encodeURIComponent(token)}` : '/api/job/stop';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({}),
  });
  if (!res.ok) throw new Error(`Failed to stop pipeline: ${res.statusText}`);
  return res.json();
}

export async function fetchStockAnalysis(symbol: string): Promise<StockData> {
  const token = getStoredToken();
  const query = new URLSearchParams({ symbol });
  if (token) query.set('token', token);
  const res = await fetch(`/api/stock?${query.toString()}`, {
    headers: getAuthHeaders(),
    cache: 'no-store',
  });
  if (!res.ok) throw new Error(`Failed to analyze stock: ${res.statusText}`);
  return res.json();
}

export async function fetchStockHistory(): Promise<StockData[]> {
  const token = getStoredToken();
  const url = token ? `/api/stock/history?token=${encodeURIComponent(token)}` : '/api/stock/history';
  const res = await fetch(url, {
    headers: getAuthHeaders(),
    cache: 'no-store',
  });
  if (!res.ok) return [];
  return res.json();
}

export async function executeSearch(query: string): Promise<SearchResult> {
  const token = getStoredToken();
  const params = new URLSearchParams({ q: query });
  if (token) params.set('token', token);
  const res = await fetch(`/api/search?${params.toString()}`, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Search error: ${res.statusText}`);
  return res.json();
}

export async function downloadPdfFile(url: string, filename: string): Promise<void> {
  const token = getStoredToken();
  let targetUrl = url;
  if (!targetUrl.includes('_t=')) {
    targetUrl += (targetUrl.includes('?') ? '&' : '?') + `_t=${Date.now()}`;
  }
  if (token && !targetUrl.includes('token=')) {
    targetUrl += (targetUrl.includes('?') ? '&' : '?') + `token=${encodeURIComponent(token)}`;
  }
  const res = await fetch(targetUrl, {
    headers: { ...getAuthHeaders(), 'Cache-Control': 'no-cache', 'Pragma': 'no-cache' },
    cache: 'no-store',
  });
  if (!res.ok) throw new Error(`Failed to download PDF (${res.status})`);
  const blob = await res.blob();
  const file = new File([blob], filename, { type: 'application/pdf' });

  // Native iOS PWA & Mobile Web Share (Zero-leak: only file, no text/url/host)
  if (typeof navigator !== 'undefined' && navigator.canShare && navigator.canShare({ files: [file] })) {
    try {
      await navigator.share({ files: [file] });
      return;
    } catch (shareErr: any) {
      if (shareErr?.name === 'AbortError') return;
    }
  }

  // Desktop / standard browser fallback
  const blobUrl = window.URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = blobUrl;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => window.URL.revokeObjectURL(blobUrl), 3000);
}

export async function downloadStockPdf(symbol: string): Promise<void> {
  const token = getStoredToken();
  const params = new URLSearchParams({ symbol, _t: Date.now().toString() });
  if (token) params.set('token', token);
  return downloadPdfFile(`/api/stock/pdf?${params.toString()}`, `${symbol}_Analysis.pdf`);
}

export function getJobPdfUrl(fileName: string): string {
  const token = getStoredToken();
  const params = new URLSearchParams({
    file: fileName,
    _t: Date.now().toString(),
  });
  if (token) params.set('token', token);
  return `/api/job/pdf?${params.toString()}`;
}

export async function fetchJobHistory(): Promise<JobHistoryResponse> {
  const token = getStoredToken();
  const url = token ? `/api/job/history?token=${encodeURIComponent(token)}` : '/api/job/history';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Failed to fetch job history: ${res.statusText}`);
  return res.json();
}

export async function removeJobHistory(jobKey: string): Promise<{ status: string; job_key: string; message?: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/history/remove?token=${encodeURIComponent(token)}` : '/api/job/history/remove';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ job_key: jobKey }),
  });
  if (!res.ok) throw new Error(`Failed to remove job: ${res.statusText}`);
  return res.json();
}

export async function reapplyJob(job: {
  job_key: string;
  company: string;
  title: string;
  apply_url?: string;
}): Promise<{ status: string; job_key: string; pid?: number; message?: string }> {
  const token = getStoredToken();
  const url = token ? `/api/job/history/reapply?token=${encodeURIComponent(token)}` : '/api/job/history/reapply';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(job),
  });
  if (!res.ok) throw new Error(`Failed to reapply job: ${res.statusText}`);
  return res.json();
}

export async function syncJobCalendar(): Promise<{
  status: string;
  action?: string;
  total_keys?: number;
  message?: string;
  html_link?: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/calendar/sync?token=${encodeURIComponent(token)}` : '/api/job/calendar/sync';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to sync calendar: ${res.statusText}`);
  return res.json();
}

export async function pullJobCalendar(): Promise<{
  status: string;
  new_keys_added?: number;
  total_applied_keys?: number;
  new_history_entries?: number;
  message?: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/calendar/pull?token=${encodeURIComponent(token)}` : '/api/job/calendar/pull';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to pull calendar sync: ${res.statusText}`);
  return res.json();
}

export async function fetchRawAppliedJobs(): Promise<{
  applied_keys: string[];
  count: number;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/applied_raw?token=${encodeURIComponent(token)}` : '/api/job/applied_raw';
  const res = await fetch(url, {
    headers: getAuthHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to fetch applied jobs: ${res.statusText}`);
  return res.json();
}

export async function importRawAppliedJobs(keys: string[] | string): Promise<{
  status: string;
  new_keys_added?: number;
  total_applied_keys?: number;
  message?: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/job/applied_raw?token=${encodeURIComponent(token)}` : '/api/job/applied_raw';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ keys }),
  });
  if (!res.ok) throw new Error(`Failed to import applied jobs: ${res.statusText}`);
  return res.json();
}

export async function fetchJobContacts(jobKey: string, forceRefresh = false): Promise<JobContactsResponse> {
  const token = getStoredToken();
  const url = token ? `/api/job/contacts?token=${encodeURIComponent(token)}` : '/api/job/contacts';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ job_key: jobKey, force_refresh: forceRefresh }),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok || payload.ok === false) {
    throw new Error(payload.error || `Failed to fetch contacts (${res.status})`);
  }
  return payload as JobContactsResponse;
}

export async function fetchSimplifyStatus(): Promise<SimplifyStatus> {
  const token = getStoredToken();
  const url = token ? `/api/simplify/status?token=${encodeURIComponent(token)}` : '/api/simplify/status';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Failed to fetch Simplify status: ${res.statusText}`);
  return res.json();
}

export async function triggerSimplifyLogin(): Promise<{
  ok: boolean;
  status?: string;
  login_in_progress?: boolean;
  message?: string;
  error?: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/simplify/login?token=${encodeURIComponent(token)}` : '/api/simplify/login';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({}),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.error || `Failed to start Simplify login (${res.status})`);
  return payload;
}

export async function retrySimplifyUpload(reqBody: {
  job_key?: string;
  resume_pdf?: string;
}): Promise<{
  ok: boolean;
  simplify_upload?: SimplifyUploadResult;
  message?: string;
  error?: string;
}> {
  const token = getStoredToken();
  const url = token ? `/api/simplify/upload?token=${encodeURIComponent(token)}` : '/api/simplify/upload';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(reqBody),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.error || `Failed to upload to Simplify (${res.status})`);
  return payload;
}

export async function fetchAssistantCapabilities(): Promise<AssistantCapabilitiesResponse> {
  const token = getStoredToken();
  const url = token ? `/api/assistant/capabilities?token=${encodeURIComponent(token)}` : '/api/assistant/capabilities';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Failed to load assistant capabilities (${res.status})`);
  return res.json();
}

export async function fetchNoiroHealth(): Promise<NoiroHealthStatus> {
  const token = getStoredToken();
  const url = token ? `/api/assistant/noiro/health?token=${encodeURIComponent(token)}` : '/api/assistant/noiro/health';
  const res = await fetch(url, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Failed to check Noiro health (${res.status})`);
  return res.json();
}

export async function sendAssistantChat(reqBody: {
  session_id: string;
  message?: string;
  action?: AssistantAction;
  persona?: AssistantPersona;
}): Promise<AssistantChatResponse> {
  const token = getStoredToken();
  const url = token ? `/api/assistant/chat?token=${encodeURIComponent(token)}` : '/api/assistant/chat';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(reqBody),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.message || payload.error || `Assistant error (${res.status})`);
  return payload;
}

export async function pollAssistantTask(taskId: string): Promise<AssistantTaskResponse> {
  const token = getStoredToken();
  const params = new URLSearchParams({ id: taskId });
  if (token) params.set('token', token);
  const res = await fetch(`/api/assistant/task?${params.toString()}`, { headers: getAuthHeaders() });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.error || `Task status error (${res.status})`);
  return payload;
}

export async function resetAssistantSession(sessionId: string): Promise<{ ok: boolean }> {
  const token = getStoredToken();
  const url = token ? `/api/assistant/reset?token=${encodeURIComponent(token)}` : '/api/assistant/reset';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ session_id: sessionId }),
  });
  if (!res.ok) throw new Error(`Failed to reset assistant session (${res.status})`);
  return res.json();
}

export async function fetchFlightTrackers(includeExpired = false): Promise<{
  trackers: FlightTrackerItem[];
  poll_status: FlightPollStatus;
}> {
  const token = getStoredToken();
  const params = new URLSearchParams();
  if (includeExpired) params.set('include_expired', '1');
  if (token) params.set('token', token);
  const qs = params.toString();
  const res = await fetch(`/api/flights/trackers${qs ? `?${qs}` : ''}`, { headers: getAuthHeaders() });
  if (!res.ok) throw new Error(`Failed to load trackers (${res.status})`);
  return res.json();
}

export async function cancelFlightTrackerApi(reqBody: {
  tracker_id?: string;
  origin?: string;
  destination?: string;
}): Promise<{ ok: boolean; message?: string }> {
  const token = getStoredToken();
  const url = token ? `/api/flights/trackers/cancel?token=${encodeURIComponent(token)}` : '/api/flights/trackers/cancel';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(reqBody),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.message || payload.error || `Failed to cancel tracker (${res.status})`);
  return payload;
}

export async function pollFlightTrackersApi(reqBody: {
  session_id: string;
  tracker_id?: string;
}): Promise<AssistantChatResponse> {
  const token = getStoredToken();
  const url = token ? `/api/flights/trackers/poll?token=${encodeURIComponent(token)}` : '/api/flights/trackers/poll';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify(reqBody),
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(payload.message || payload.error || `Failed to poll trackers (${res.status})`);
  return payload;
}

export async function fetchNoiroSpeech(text: string, mood?: string): Promise<Blob> {
  const token = getStoredToken();
  const url = token ? `/api/assistant/noiro/speak?token=${encodeURIComponent(token)}` : '/api/assistant/noiro/speak';
  const res = await fetch(url, {
    method: 'POST',
    headers: getAuthHeaders(),
    body: JSON.stringify({ text, mood: mood || 'polite_cold' }),
  });
  if (!res.ok) {
    throw new Error(`Noiro TTS failed (${res.status})`);
  }
  return res.blob();
}
