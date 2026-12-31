import React, { useEffect, useRef, useState } from 'react';
import {
  Send,
  Loader2,
  RotateCcw,
  HelpCircle,
  Plane,
  BellRing,
  CloudSun,
  Globe,
  Copy,
  Check,
  Sparkles,
  Volume2,
  VolumeX,
} from 'lucide-react';
import {
  AssistantAction,
  AssistantCapabilitiesResponse,
  AssistantChatResponse,
  AssistantMessage,
  AssistantOrbState,
  AssistantPersona,
  FollowupChip,
} from '../types/orion';
import {
  cancelFlightTrackerApi,
  fetchAssistantCapabilities,
  fetchNoiroSpeech,
  pollAssistantTask,
  pollFlightTrackersApi,
  resetAssistantSession,
  sendAssistantChat,
} from '../api/client';
import { OrionSphereAvatar } from './OrionSphereAvatar';
import { FlightResultCard } from './FlightResultCard';
import { FlightTrackersCard } from './FlightTrackersCard';
import { WebLinksCard } from './WebLinksCard';

function isSafeHttpUrl(url: string): string | null {
  try {
    const parsed = new URL(url.trim());
    if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
      return parsed.toString();
    }
  } catch {
    // invalid URL
  }
  return null;
}

function renderMessageText(text: string, isNoiro: boolean): React.ReactNode {
  if (!text) return null;
  const linkClass = isNoiro
    ? 'underline text-rose-300 hover:text-rose-200 break-all'
    : 'underline text-cyan-300 hover:text-cyan-200 break-all';
  const pattern = /(\[[^\]]+\]\(https?:\/\/[^\s)]+\)|https?:\/\/[^\s<>"']+)/gi;
  const nodes: React.ReactNode[] = [];
  let lastIndex = 0;
  let match: RegExpExecArray | null;

  while ((match = pattern.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    let label = token;
    let rawHref = token;
    let trailing = '';

    const mdMatch = /^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/i.exec(token);
    if (mdMatch) {
      label = mdMatch[1];
      rawHref = mdMatch[2];
    } else {
      const punctMatch = /^(.*?)([.,!?;:)\]]+)$/.exec(rawHref);
      if (punctMatch) {
        rawHref = punctMatch[1];
        trailing = punctMatch[2];
        label = rawHref;
      }
    }

    const safeHref = isSafeHttpUrl(rawHref);
    if (safeHref) {
      nodes.push(
        <a
          key={`${match.index}_${safeHref}`}
          href={safeHref}
          target="_blank"
          rel="noopener noreferrer"
          className={linkClass}
        >
          {label}
        </a>
      );
      if (trailing) nodes.push(trailing);
    } else {
      nodes.push(token);
    }
    lastIndex = pattern.lastIndex;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes.length > 0 ? nodes : text;
}

const SESSION_KEY = 'orion_dashboard_session_id';

function getSessionId(): string {
  try {
    let sid = sessionStorage.getItem(SESSION_KEY);
    if (!sid) {
      sid = `sess_${Math.random().toString(36).slice(2, 10)}`;
      sessionStorage.setItem(SESSION_KEY, sid);
    }
    return sid;
  } catch {
    return 'default';
  }
}

interface OrionAssistantPanelProps {
  isAuthed?: boolean;
  onStockUpdated?: (symbol?: string) => void;
}

function extractStockSymbolFromResponse(
  res: AssistantChatResponse,
  lastUserMessage: string
): { isStock: boolean; symbol?: string } {
  const trimmedUser = lastUserMessage.trim();
  const cmdMatch = /^\/stock\s+\$?([A-Za-z0-9.\-]{1,12})/i.exec(trimmedUser);
  const isStockCard =
    res.card?.type === 'web_links' &&
    (Boolean(res.card.query && /\bstock\b/i.test(res.card.query)) ||
      res.card.links.some(
        (l) => /tradingview\.com\/symbols\//i.test(l.url) || /finance\.yahoo\.com\/quote\//i.test(l.url)
      ));

  if (!isStockCard && !(cmdMatch && res.assistant_state === 'success')) {
    return { isStock: false };
  }

  let symbol: string | undefined;
  if (res.card?.type === 'web_links') {
    if (res.card.query) {
      const qMatch = /^([A-Za-z0-9.\-]{1,12})\s+stock$/i.exec(res.card.query.trim());
      if (qMatch) symbol = qMatch[1].toUpperCase();
    }
    if (!symbol) {
      for (const link of res.card.links) {
        const urlMatch = /(?:tradingview\.com\/symbols|finance\.yahoo\.com\/quote)\/([A-Za-z0-9.\-]{1,12})/i.exec(
          link.url
        );
        if (urlMatch) {
          symbol = urlMatch[1].toUpperCase();
          break;
        }
      }
    }
  }
  if (!symbol && cmdMatch) {
    symbol = cmdMatch[1].toUpperCase();
  }
  return { isStock: true, symbol };
}

export const OrionAssistantPanel: React.FC<OrionAssistantPanelProps> = ({
  isAuthed = true,
  onStockUpdated,
}) => {
  const [sessionId] = useState<string>(getSessionId);
  const [persona, setPersona] = useState<AssistantPersona>('orion');
  const [messages, setMessages] = useState<AssistantMessage[]>([]);
  const [input, setInput] = useState('');
  const [orbState, setOrbState] = useState<AssistantOrbState>('idle');
  const [isBusy, setIsBusy] = useState(false);
  const [liveProgress, setLiveProgress] = useState<string | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [showCapabilities, setShowCapabilities] = useState(false);
  const [capabilities, setCapabilities] = useState<AssistantCapabilitiesResponse | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [noiroVoiceEnabled, setNoiroVoiceEnabled] = useState(true);

  const pollTimerRef = useRef<number | null>(null);
  const scrollEndRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);
  const lastUserMessageRef = useRef('');
  const activeAudioRef = useRef<HTMLAudioElement | null>(null);
  const activeAudioUrlRef = useRef<string | null>(null);

  const stopNoiroAudio = () => {
    if (activeAudioRef.current) {
      activeAudioRef.current.pause();
      activeAudioRef.current = null;
    }
    if (activeAudioUrlRef.current) {
      window.URL.revokeObjectURL(activeAudioUrlRef.current);
      activeAudioUrlRef.current = null;
    }
  };

  const playNoiroAudio = async (text: string, mood?: string) => {
    if (!noiroVoiceEnabled || !text.trim()) return;
    try {
      const wavBlob = await fetchNoiroSpeech(text, mood);
      if (!mountedRef.current) return;
      stopNoiroAudio();
      const url = window.URL.createObjectURL(wavBlob);
      activeAudioUrlRef.current = url;
      const audio = new Audio(url);
      activeAudioRef.current = audio;
      audio.onended = () => stopNoiroAudio();
      audio.onerror = () => stopNoiroAudio();
      await audio.play().catch(() => stopNoiroAudio());
    } catch {
      // Non-fatal: keep text response readable even if audio fails
    }
  };

  const stopPolling = () => {
    if (pollTimerRef.current !== null) {
      window.clearInterval(pollTimerRef.current);
      pollTimerRef.current = null;
    }
  };

  const refreshCapabilities = () => {
    fetchAssistantCapabilities()
      .then((res) => {
        if (mountedRef.current) setCapabilities(res);
      })
      .catch(() => {});
  };

  useEffect(() => {
    mountedRef.current = true;
    if (isAuthed) {
      refreshCapabilities();
    }
    return () => {
      mountedRef.current = false;
      stopPolling();
      stopNoiroAudio();
    };
  }, [isAuthed]);

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages, liveProgress]);

  const appendAssistantResponse = (res: AssistantChatResponse) => {
    const nextOrb: AssistantOrbState = res.assistant_state || 'idle';
    setOrbState(nextOrb);
    const respPersona: AssistantPersona = res.persona === 'noiro' ? 'noiro' : res.persona === 'orion' ? 'orion' : persona;
    if (res.persona === 'noiro' || res.persona === 'orion') {
      setPersona(res.persona);
    }
    const msg: AssistantMessage = {
      id: `asst_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      role: 'assistant',
      persona: respPersona,
      mood: res.mood,
      text: res.message || 'Done.',
      card: res.card,
      followups: res.followups,
      timestamp: Date.now(),
    };
    setMessages((prev) => [...prev, msg]);
    refreshCapabilities();
    const lastUserMessage = lastUserMessageRef.current;
    lastUserMessageRef.current = '';
    if (nextOrb !== 'error') {
      const stockInfo = extractStockSymbolFromResponse(res, lastUserMessage);
      if (stockInfo.isStock) {
        onStockUpdated?.(stockInfo.symbol);
      }
    }
    if (respPersona === 'noiro' && nextOrb !== 'error' && noiroVoiceEnabled && res.message) {
      void playNoiroAudio(res.message, res.mood);
    }
  };

  const startTaskPolling = (taskId: string, initialProgress?: string) => {
    stopPolling();
    setOrbState('searching');
    setIsBusy(true);
    setLiveProgress(initialProgress || 'Working...');
    setElapsedSec(0);

    const pollOnce = async () => {
      try {
        const task = await pollAssistantTask(taskId);
        if (!mountedRef.current) return;
        setLiveProgress(task.latest_progress || 'Working...');
        setElapsedSec(Math.round(task.elapsed_sec || 0));

        if (task.status !== 'running') {
          stopPolling();
          setIsBusy(false);
          setLiveProgress(null);
          if (task.result) {
            appendAssistantResponse(task.result);
          } else {
            appendAssistantResponse({
              status: 'error',
              assistant_state: 'error',
              message: task.error || 'Background task failed.',
            });
          }
        }
      } catch (err: unknown) {
        if (!mountedRef.current) return;
        stopPolling();
        setIsBusy(false);
        setLiveProgress(null);
        appendAssistantResponse({
          status: 'error',
          assistant_state: 'error',
          message: err instanceof Error ? err.message : 'Lost connection while polling task.',
        });
      }
    };

    pollOnce();
    pollTimerRef.current = window.setInterval(pollOnce, 1200);
  };

  const dispatchTurn = async (opts: { message?: string; action?: AssistantAction; userLabel?: string }) => {
    if (isBusy) return;

    const userText = (opts.userLabel || opts.message || '').trim();
    lastUserMessageRef.current = (opts.message || opts.userLabel || '').trim();
    if (userText) {
      setMessages((prev) => [
        ...prev,
        {
          id: `usr_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
          role: 'user',
          text: userText,
          timestamp: Date.now(),
        },
      ]);
    }

    setShowCapabilities(false);
    setIsBusy(true);
    setOrbState('searching');

    try {
      const res = await sendAssistantChat({
        session_id: sessionId,
        message: opts.message,
        action: opts.action,
        persona,
      });
      if (!mountedRef.current) return;

      if (res.persona === 'noiro' || res.persona === 'orion') {
        setPersona(res.persona);
      }

      if (res.status === 'running' && res.task_id) {
        startTaskPolling(res.task_id, res.latest_progress);
        return;
      }

      setIsBusy(false);
      appendAssistantResponse(res);
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      setIsBusy(false);
      appendAssistantResponse({
        status: 'error',
        assistant_state: 'error',
        message: err instanceof Error ? err.message : 'Assistant request failed.',
      });
    }
  };

  const handleChipClick = (chip: FollowupChip) => {
    if (chip.prefill) {
      setInput(chip.prefill);
      setShowCapabilities(false);
      inputRef.current?.focus();
      return;
    }
    if (chip.action) {
      dispatchTurn({ action: chip.action, userLabel: chip.label });
      return;
    }
    if (chip.message) {
      dispatchTurn({ message: chip.message, userLabel: chip.message });
    }
  };

  const handleSubmit = (e?: React.FormEvent) => {
    e?.preventDefault();
    const trimmed = input.trim();
    if (!trimmed || isBusy) return;
    setInput('');
    dispatchTurn({ message: trimmed });
  };

  const handleReset = async () => {
    stopPolling();
    lastUserMessageRef.current = '';
    setIsBusy(false);
    setLiveProgress(null);
    setMessages([]);
    setOrbState('idle');
    setPersona('orion');
    setShowCapabilities(false);
    try {
      await resetAssistantSession(sessionId);
    } catch {
      // Ignore reset network hiccup
    }
  };

  const handlePollTrackers = async (trackerId?: string) => {
    if (isBusy) return;
    lastUserMessageRef.current = '';
    setIsBusy(true);
    setOrbState('searching');
    try {
      const res = await pollFlightTrackersApi({ session_id: sessionId, tracker_id: trackerId });
      if (!mountedRef.current) return;
      if (res.status === 'running' && res.task_id) {
        startTaskPolling(res.task_id, res.latest_progress);
      } else {
        setIsBusy(false);
        appendAssistantResponse(res);
      }
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      setIsBusy(false);
      appendAssistantResponse({
        status: 'error',
        assistant_state: 'error',
        message: err instanceof Error ? err.message : 'Failed to poll trackers.',
      });
    }
  };

  const handleCancelTracker = async (trackerId: string) => {
    if (isBusy) return;
    lastUserMessageRef.current = '';
    setIsBusy(true);
    try {
      const res = await cancelFlightTrackerApi({ tracker_id: trackerId });
      if (!mountedRef.current) return;
      setIsBusy(false);
      dispatchTurn({
        action: { type: 'list_trackers', payload: {} },
        userLabel: `Stopped tracker ${trackerId}`,
      });
      if (!res.ok && res.message) {
        appendAssistantResponse({ status: 'error', assistant_state: 'error', message: res.message });
      }
    } catch (err: unknown) {
      if (!mountedRef.current) return;
      setIsBusy(false);
      appendAssistantResponse({
        status: 'error',
        assistant_state: 'error',
        message: err instanceof Error ? err.message : 'Failed to cancel tracker.',
      });
    }
  };

  const copyMessage = (id: string, text: string) => {
    navigator.clipboard.writeText(text);
    setCopiedId(id);
    setTimeout(() => setCopiedId(null), 1800);
  };

  const groupIcon = (id: string) => {
    if (id === 'flight_search') return <Plane className="w-3.5 h-3.5 text-cyan-400" />;
    if (id === 'flight_tracker') return <BellRing className="w-3.5 h-3.5 text-amber-400" />;
    if (id === 'weather') return <CloudSun className="w-3.5 h-3.5 text-sky-400" />;
    return <Globe className="w-3.5 h-3.5 text-emerald-400" />;
  };

  const statusBadgeText =
    orbState === 'searching'
      ? 'SCANNING'
      : orbState === 'awaiting_followup'
        ? 'AWAITING REPLY'
        : orbState === 'error'
          ? 'ATTENTION'
          : 'ONLINE';

  const hasConversation = messages.length > 0 || isBusy;
  const activeCount = capabilities?.active_trackers_count ?? 0;
  const isNoiro = persona === 'noiro';
  const noiroOnline = capabilities?.noiro_status?.online ?? false;

  const switchPersona = (target: AssistantPersona) => {
    if (isBusy || target === persona) return;
    dispatchTurn({
      action: { type: 'set_persona', payload: { persona: target } },
      userLabel: target === 'noiro' ? 'Switch to Noiro' : 'Switch to Orion',
    });
  };

  return (
    <section
      className={`nexus-glass rounded-2xl p-4 md:p-5 flex flex-col min-h-[480px] max-h-[680px] transition-colors ${
        isNoiro ? 'border border-rose-500/35 shadow-[0_0_24px_rgba(244,63,94,0.12)]' : ''
      }`}
    >
      {/* Compact Header */}
      <div
        className={`flex items-center justify-between gap-2 pb-3 border-b flex-shrink-0 ${
          isNoiro ? 'border-rose-900/45' : 'border-sky-900/30'
        }`}
      >
        <div className="flex items-center space-x-2.5 min-w-0">
          {hasConversation && <OrionSphereAvatar state={orbState} persona={persona} size={50} />}
          <div className="min-w-0">
            <h2
              className={`text-xs md:text-sm font-bold font-mono tracking-wider uppercase truncate ${
                isNoiro ? 'text-rose-200' : 'text-slate-100'
              }`}
            >
              {isNoiro ? 'Noiro — Local Unfiltered' : 'Orion Assistant & Flights'}
            </h2>
            <div className="flex items-center space-x-2 mt-0.5 text-[10px] font-mono">
              <span
                className={`inline-flex items-center space-x-1 px-1.5 py-0.5 rounded border ${
                  isNoiro
                    ? orbState === 'error'
                      ? 'bg-rose-950/70 text-rose-300 border-rose-500/50'
                      : 'bg-rose-950/50 text-rose-300 border-rose-500/40'
                    : orbState === 'searching'
                      ? 'bg-cyan-950/60 text-cyan-300 border-cyan-500/40'
                      : orbState === 'awaiting_followup'
                        ? 'bg-amber-950/50 text-amber-300 border-amber-500/40'
                        : 'bg-emerald-950/40 text-emerald-300 border-emerald-600/30'
                }`}
              >
                <span>{statusBadgeText}</span>
              </span>
              {!isNoiro && activeCount > 0 && (
                <button
                  type="button"
                  onClick={() => dispatchTurn({ action: { type: 'list_trackers', payload: {} }, userLabel: 'List active trackers' })}
                  className="inline-flex items-center space-x-1 px-1.5 py-0.5 rounded bg-sky-950/60 hover:bg-sky-900/60 border border-sky-700/40 text-sky-300 transition"
                  title="View active flight price trackers"
                >
                  <BellRing className="w-2.5 h-2.5" />
                  <span>{activeCount} tracked</span>
                </button>
              )}
            </div>
          </div>
        </div>

        <div className="flex items-center space-x-1.5 flex-shrink-0">
          {/* ORION / NOIRO Toggle Pill */}
          <div
            className="inline-flex items-center rounded-lg bg-slate-950/90 border border-slate-800 p-0.5 text-[10px] font-mono"
            role="group"
            aria-label="Persona selector"
          >
            <button
              type="button"
              disabled={isBusy}
              onClick={() => switchPersona('orion')}
              className={`px-2 py-1 rounded-md transition ${
                !isNoiro
                  ? 'bg-cyan-500/20 text-cyan-200 border border-cyan-400/40'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              ORION
            </button>
            <button
              type="button"
              disabled={isBusy}
              onClick={() => switchPersona('noiro')}
              title={noiroOnline ? 'Local Noiro server online' : 'Local Noiro server offline'}
              className={`inline-flex items-center space-x-1 px-2 py-1 rounded-md transition ${
                isNoiro
                  ? 'bg-rose-500/25 text-rose-200 border border-rose-500/50'
                  : 'text-slate-400 hover:text-rose-200'
              }`}
            >
              <span
                className={`w-1.5 h-1.5 rounded-full ${
                  noiroOnline ? 'bg-emerald-400' : 'bg-rose-500/70'
                }`}
              />
              <span>NOIRO</span>
            </button>
          </div>

          {isNoiro && (
            <button
              type="button"
              onClick={() => {
                setNoiroVoiceEnabled((prev) => {
                  const next = !prev;
                  if (!next) stopNoiroAudio();
                  return next;
                });
              }}
              className={`inline-flex items-center space-x-1 px-2 py-1.5 rounded-lg text-[11px] font-mono border transition ${
                noiroVoiceEnabled
                  ? 'bg-rose-950/60 text-rose-200 border-rose-500/45 hover:bg-rose-900/60'
                  : 'bg-slate-900/90 text-slate-400 border-slate-700 hover:text-slate-200'
              }`}
              title={noiroVoiceEnabled ? 'Mute Noiro local voice' : 'Unmute Noiro local voice'}
            >
              {noiroVoiceEnabled ? <Volume2 className="w-3.5 h-3.5" /> : <VolumeX className="w-3.5 h-3.5" />}
            </button>
          )}

          {!isNoiro && (
            <button
              type="button"
              onClick={() => setShowCapabilities((prev) => !prev)}
              className={`inline-flex items-center space-x-1 px-2.5 py-1.5 rounded-lg text-[11px] font-mono border transition ${
                showCapabilities
                  ? 'bg-cyan-500/20 text-cyan-200 border-cyan-400/50'
                  : 'bg-slate-900/90 hover:bg-slate-800 text-slate-300 border-sky-900/40'
              }`}
              title="Show list of things you can say"
            >
              <HelpCircle className="w-3.5 h-3.5 text-cyan-400" />
              <span className="hidden sm:inline">Prompts</span>
            </button>
          )}

          {hasConversation && (
            <button
              type="button"
              onClick={handleReset}
              className="inline-flex items-center space-x-1 px-2.5 py-1.5 rounded-lg text-[11px] font-mono bg-slate-900/90 hover:bg-slate-800 text-slate-300 border border-sky-900/40 transition"
              title="Start a fresh conversation"
            >
              <RotateCcw className="w-3.5 h-3.5" />
              <span className="hidden sm:inline">New</span>
            </button>
          )}
        </div>
      </div>

      {/* Main Scrollable Body: Welcome Capabilities OR Conversation Stream */}
      <div className="flex-1 overflow-y-auto custom-scroll py-3 space-y-3 min-h-0">
        {(!hasConversation || showCapabilities) && (
          <div className="space-y-3">
            {!hasConversation && (
              <div className="flex flex-col items-center text-center pt-1 pb-2 space-y-1.5">
                <OrionSphereAvatar state={orbState} persona={persona} size={126} />
                <div
                  className={`text-xs font-mono font-bold tracking-wide flex items-center space-x-1 ${
                    isNoiro ? 'text-rose-300' : 'text-cyan-300'
                  }`}
                >
                  <Sparkles className="w-3.5 h-3.5" />
                  <span>{isNoiro ? 'NOIRO SANDBOX ACTIVE' : 'WHAT CAN I HELP YOU WITH?'}</span>
                </div>
                <p className="text-[11px] font-mono text-slate-400 max-w-sm">
                  {isNoiro
                    ? 'Local unfiltered mode on <LOCAL_HOST>. Use /search <query>, /scrape <url>, /stock <TICKER>, or ask for a link.'
                    : "Pick a prompt below or ask naturally — I'll guide you with follow-ups for dates, duration, or tracking."}
                </p>
              </div>
            )}

            {!isNoiro ? (
              <div className="space-y-2.5">
                {(capabilities?.groups || []).map((grp) => (
                  <div
                    key={grp.id}
                    className="rounded-xl bg-slate-950/65 border border-sky-900/35 p-2.5 space-y-1.5"
                  >
                    <div className="flex items-center space-x-1.5 text-[11px] font-mono font-bold text-slate-200">
                      {groupIcon(grp.id)}
                      <span>{grp.title}</span>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {grp.items.map((item) => (
                        <button
                          key={item.label}
                          type="button"
                          disabled={isBusy}
                          onClick={() => handleChipClick(item)}
                          className="text-left px-2.5 py-1 rounded-lg bg-slate-900/90 hover:bg-cyan-950/60 border border-sky-800/40 hover:border-cyan-400/50 text-[11px] font-mono text-cyan-200 transition disabled:opacity-50"
                        >
                          {item.label}
                        </button>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="rounded-xl bg-slate-950/75 border border-rose-900/45 p-2.5 space-y-1.5">
                <div className="text-[11px] font-mono font-bold text-rose-200">
                  Noiro Sandbox Commands
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {[
                    { label: '/stock NVDA', message: '/stock NVDA' },
                    { label: '/search latest AI chip news', message: '/search latest AI chip news' },
                    { label: '/scrape ...', prefill: '/scrape https://' },
                    { label: 'Give me a link to...', prefill: 'Give me a link to ' },
                    { label: 'Switch back to Orion', action: { type: 'set_persona', payload: { persona: 'orion' } } },
                  ].map((item) => (
                    <button
                      key={item.label}
                      type="button"
                      disabled={isBusy}
                      onClick={() => handleChipClick(item)}
                      className="text-left px-2.5 py-1 rounded-lg bg-slate-900/90 hover:bg-rose-950/60 border border-rose-800/45 hover:border-rose-400/55 text-[11px] font-mono text-rose-200 transition disabled:opacity-50"
                    >
                      {item.label}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Chat Messages */}
        {messages.map((msg, index) => {
          const isLatestAssistant =
            msg.role === 'assistant' && index === messages.length - 1 && !isBusy;

          return (
            <div
              key={msg.id}
              className={`flex flex-col ${msg.role === 'user' ? 'items-end' : 'items-start'}`}
            >
              <div
                className={`max-w-[94%] rounded-xl px-3.5 py-2.5 text-xs font-mono leading-relaxed ${
                  msg.role === 'user'
                    ? isNoiro
                      ? 'bg-rose-600/20 border border-rose-500/40 text-rose-100'
                      : 'bg-cyan-600/20 border border-cyan-500/40 text-cyan-100'
                    : msg.persona === 'noiro'
                      ? 'bg-slate-950/90 border border-rose-500/40 text-rose-50 w-full'
                      : 'bg-slate-950/85 border border-sky-900/40 text-slate-200 w-full'
                }`}
              >
                {msg.role === 'assistant' && (
                  <div className="flex items-center justify-between mb-1">
                    <span
                      className={`text-[9px] font-bold tracking-widest uppercase px-1.5 py-0.5 rounded border ${
                        msg.persona === 'noiro'
                          ? 'bg-rose-950/70 text-rose-300 border-rose-500/40'
                          : 'bg-cyan-950/60 text-cyan-300 border-cyan-500/30'
                      }`}
                    >
                      {msg.persona === 'noiro' ? 'NOIRO' : 'ORION'}
                    </span>
                  </div>
                )}
                <div className="flex items-start justify-between gap-2">
                  <div className="whitespace-pre-wrap break-words flex-1">
                    {renderMessageText(msg.text, msg.persona === 'noiro')}
                  </div>
                  {msg.role === 'assistant' && (
                    <button
                      type="button"
                      onClick={() => copyMessage(msg.id, msg.text)}
                      className="text-slate-500 hover:text-cyan-300 transition flex-shrink-0 pt-0.5"
                      title="Copy response"
                    >
                      {copiedId === msg.id ? (
                        <Check className="w-3 h-3 text-emerald-400" />
                      ) : (
                        <Copy className="w-3 h-3" />
                      )}
                    </button>
                  )}
                </div>

                {msg.card?.type === 'flight_search' && <FlightResultCard data={msg.card.data} />}

                {msg.card?.type === 'flight_trackers' && (
                  <FlightTrackersCard
                    trackers={msg.card.trackers}
                    pollStatus={msg.card.poll_status}
                    isBusy={isBusy}
                    onPollNow={handlePollTrackers}
                    onCancelTracker={handleCancelTracker}
                  />
                )}

                {msg.card?.type === 'web_links' && (
                  <WebLinksCard
                    links={msg.card.links}
                    query={msg.card.query}
                    primaryLabel={msg.card.primary_label}
                    isNoiro={msg.persona === 'noiro'}
                  />
                )}
              </div>

              {/* Follow-up Quick-Reply Chips */}
              {isLatestAssistant && msg.followups && msg.followups.length > 0 && (
                <div className="flex flex-wrap gap-1.5 mt-2">
                  {msg.followups.map((chip) => (
                    <button
                      key={chip.label}
                      type="button"
                      disabled={isBusy}
                      onClick={() => handleChipClick(chip)}
                      className={`px-2.5 py-1 rounded-lg active:scale-95 border text-[11px] font-mono transition disabled:opacity-50 ${
                        isNoiro
                          ? 'bg-rose-950/50 hover:bg-rose-900/60 border-rose-500/40 hover:border-rose-400/70 text-rose-200'
                          : 'bg-sky-950/60 hover:bg-cyan-950/70 border-cyan-500/35 hover:border-cyan-400/70 text-cyan-200'
                      }`}
                    >
                      {chip.label}
                    </button>
                  ))}
                </div>
              )}
            </div>
          );
        })}

        {/* Live Async Flight Scan Progress */}
        {isBusy && (
          <div className="rounded-xl bg-cyan-950/30 border border-cyan-500/35 p-3 flex items-center space-x-2.5 text-xs font-mono text-cyan-200">
            <Loader2 className="w-4 h-4 animate-spin text-cyan-400 flex-shrink-0" />
            <div className="min-w-0 flex-1">
              <div className="truncate">{liveProgress || 'Thinking...'}</div>
              {elapsedSec > 0 && (
                <div className="text-[10px] text-cyan-400/75 mt-0.5">Elapsed: {elapsedSec}s</div>
              )}
            </div>
          </div>
        )}

        <div ref={scrollEndRef} />
      </div>

      {/* Composer Bar */}
      <form
        onSubmit={handleSubmit}
        className={`pt-3 border-t flex space-x-2 flex-shrink-0 ${
          isNoiro ? 'border-rose-900/45' : 'border-sky-900/30'
        }`}
      >
        <input
          ref={inputRef}
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={isBusy}
          placeholder={
            isNoiro
              ? 'Speak freely with Noiro (/search, /scrape, /stock, /orion)...'
              : orbState === 'awaiting_followup'
                ? 'Reply or click a follow-up option above...'
                : 'Ask about flights, price tracking, weather, or web...'
          }
          className={`flex-1 px-3.5 py-2.5 bg-slate-950 border rounded-xl text-xs font-mono text-slate-100 placeholder-slate-500 focus:outline-none disabled:opacity-60 ${
            isNoiro
              ? 'border-rose-900/50 focus:border-rose-500'
              : 'border-sky-900/40 focus:border-cyan-500'
          }`}
        />
        <button
          type="submit"
          disabled={isBusy || !input.trim()}
          className={`px-3.5 py-2.5 active:scale-95 border rounded-xl text-xs font-mono font-bold transition flex items-center space-x-1.5 disabled:opacity-45 ${
            isNoiro
              ? 'bg-rose-500/20 hover:bg-rose-500/30 text-rose-200 border-rose-500/45'
              : 'bg-cyan-500/15 hover:bg-cyan-500/25 text-cyan-300 border-cyan-500/40'
          }`}
          title="Send message"
        >
          {isBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
          <span className="hidden xs:inline">ASK</span>
        </button>
      </form>
    </section>
  );
};
