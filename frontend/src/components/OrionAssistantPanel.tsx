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
} from 'lucide-react';
import {
  AssistantAction,
  AssistantCapabilitiesResponse,
  AssistantChatResponse,
  AssistantMessage,
  AssistantOrbState,
  FollowupChip,
} from '../types/orion';
import {
  cancelFlightTrackerApi,
  fetchAssistantCapabilities,
  pollAssistantTask,
  pollFlightTrackersApi,
  resetAssistantSession,
  sendAssistantChat,
} from '../api/client';
import { OrionSphereAvatar } from './OrionSphereAvatar';
import { FlightResultCard } from './FlightResultCard';
import { FlightTrackersCard } from './FlightTrackersCard';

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
}

export const OrionAssistantPanel: React.FC<OrionAssistantPanelProps> = ({ isAuthed = true }) => {
  const [sessionId] = useState<string>(getSessionId);
  const [messages, setMessages] = useState<AssistantMessage[]>([]);
  const [input, setInput] = useState('');
  const [orbState, setOrbState] = useState<AssistantOrbState>('idle');
  const [isBusy, setIsBusy] = useState(false);
  const [liveProgress, setLiveProgress] = useState<string | null>(null);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [showCapabilities, setShowCapabilities] = useState(false);
  const [capabilities, setCapabilities] = useState<AssistantCapabilitiesResponse | null>(null);
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const pollTimerRef = useRef<number | null>(null);
  const scrollEndRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const mountedRef = useRef(true);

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
    };
  }, [isAuthed]);

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' });
  }, [messages, liveProgress]);

  const appendAssistantResponse = (res: AssistantChatResponse) => {
    const nextOrb: AssistantOrbState = res.assistant_state || 'idle';
    setOrbState(nextOrb);
    const msg: AssistantMessage = {
      id: `asst_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`,
      role: 'assistant',
      text: res.message || 'Done.',
      card: res.card,
      followups: res.followups,
      timestamp: Date.now(),
    };
    setMessages((prev) => [...prev, msg]);
    refreshCapabilities();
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
      });
      if (!mountedRef.current) return;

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
    setIsBusy(false);
    setLiveProgress(null);
    setMessages([]);
    setOrbState('idle');
    setShowCapabilities(false);
    try {
      await resetAssistantSession(sessionId);
    } catch {
      // Ignore reset network hiccup
    }
  };

  const handlePollTrackers = async (trackerId?: string) => {
    if (isBusy) return;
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

  return (
    <section className="nexus-glass rounded-2xl p-4 md:p-5 flex flex-col min-h-[480px] max-h-[680px]">
      {/* Compact Header */}
      <div className="flex items-center justify-between gap-2 pb-3 border-b border-sky-900/30 flex-shrink-0">
        <div className="flex items-center space-x-2.5 min-w-0">
          {hasConversation && <OrionSphereAvatar state={orbState} size={50} />}
          <div className="min-w-0">
            <h2 className="text-xs md:text-sm font-bold font-mono tracking-wider text-slate-100 uppercase truncate">
              Orion Assistant &amp; Flights
            </h2>
            <div className="flex items-center space-x-2 mt-0.5 text-[10px] font-mono">
              <span
                className={`inline-flex items-center space-x-1 px-1.5 py-0.5 rounded border ${
                  orbState === 'searching'
                    ? 'bg-cyan-950/60 text-cyan-300 border-cyan-500/40'
                    : orbState === 'awaiting_followup'
                      ? 'bg-amber-950/50 text-amber-300 border-amber-500/40'
                      : 'bg-emerald-950/40 text-emerald-300 border-emerald-600/30'
                }`}
              >
                <span>{statusBadgeText}</span>
              </span>
              {activeCount > 0 && (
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
                <OrionSphereAvatar state={orbState} size={126} />
                <div className="text-xs font-mono font-bold text-cyan-300 tracking-wide flex items-center space-x-1">
                  <Sparkles className="w-3.5 h-3.5" />
                  <span>WHAT CAN I HELP YOU WITH?</span>
                </div>
                <p className="text-[11px] font-mono text-slate-400 max-w-sm">
                  Pick a prompt below or ask naturally — I&apos;ll guide you with follow-ups for dates, duration, or tracking.
                </p>
              </div>
            )}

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
                    ? 'bg-cyan-600/20 border border-cyan-500/40 text-cyan-100'
                    : 'bg-slate-950/85 border border-sky-900/40 text-slate-200 w-full'
                }`}
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="whitespace-pre-wrap break-words flex-1">{msg.text}</div>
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
                      className="px-2.5 py-1 rounded-lg bg-sky-950/60 hover:bg-cyan-950/70 active:scale-95 border border-cyan-500/35 hover:border-cyan-400/70 text-[11px] font-mono text-cyan-200 transition disabled:opacity-50"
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
      <form onSubmit={handleSubmit} className="pt-3 border-t border-sky-900/30 flex space-x-2 flex-shrink-0">
        <input
          ref={inputRef}
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={isBusy}
          placeholder={
            orbState === 'awaiting_followup'
              ? 'Reply or click a follow-up option above...'
              : 'Ask about flights, price tracking, weather, or web...'
          }
          className="flex-1 px-3.5 py-2.5 bg-slate-950 border border-sky-900/40 rounded-xl text-xs font-mono text-slate-100 placeholder-slate-500 focus:outline-none focus:border-cyan-500 disabled:opacity-60"
        />
        <button
          type="submit"
          disabled={isBusy || !input.trim()}
          className="px-3.5 py-2.5 bg-cyan-500/15 hover:bg-cyan-500/25 active:scale-95 text-cyan-300 border border-cyan-500/40 rounded-xl text-xs font-mono font-bold transition flex items-center space-x-1.5 disabled:opacity-45"
          title="Send message"
        >
          {isBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Send className="w-3.5 h-3.5" />}
          <span className="hidden xs:inline">ASK</span>
        </button>
      </form>
    </section>
  );
};
