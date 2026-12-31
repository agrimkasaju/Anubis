import React from 'react';
import { BellRing, ExternalLink, RefreshCw, Square, Clock, TrendingDown, AlertTriangle } from 'lucide-react';
import { FlightPollStatus, FlightTrackerItem } from '../types/orion';

interface FlightTrackersCardProps {
  trackers: FlightTrackerItem[];
  pollStatus?: FlightPollStatus;
  isBusy?: boolean;
  onPollNow?: (trackerId?: string) => void;
  onCancelTracker?: (trackerId: string) => void;
}

function isSafeGoogleFlightsUrl(url?: string | null): url is string {
  if (!url) return false;
  try {
    const parsed = new URL(url);
    return (
      parsed.protocol === 'https:' &&
      ['www.google.com', 'www.google.ca', 'google.com', 'google.ca'].includes(parsed.hostname.toLowerCase()) &&
      parsed.pathname.startsWith('/travel/flights')
    );
  } catch {
    return false;
  }
}

export const FlightTrackersCard: React.FC<FlightTrackersCardProps> = ({
  trackers,
  pollStatus,
  isBusy = false,
  onPollNow,
  onCancelTracker,
}) => {
  const formatTimestamp = (iso?: string | null) => {
    if (!iso) return 'Not polled yet';
    try {
      const dt = new Date(iso);
      return dt.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    } catch {
      return iso.slice(0, 16);
    }
  };

  return (
    <div className="mt-2.5 rounded-xl bg-slate-950/90 border border-sky-700/35 p-3 space-y-2.5 text-xs font-mono">
      {/* Scheduled Poll Banner + Manual Poll Now Button */}
      <div className="flex flex-wrap items-center justify-between gap-2 pb-2 border-b border-slate-800/80">
        <div className="flex flex-wrap items-center gap-2 text-[10px] text-slate-400">
          <div className="flex items-center space-x-1.5">
            <Clock className="w-3 h-3 text-cyan-400 flex-shrink-0" />
            <span>
              Daemon: {(pollStatus?.schedule || ['17:00', '20:30']).join(' & ')} · Last:{' '}
              <span className="text-slate-200">{formatTimestamp(pollStatus?.last_poll_timestamp)}</span>
            </span>
          </div>
          {pollStatus?.quota && (
            <span className="px-1.5 py-0.5 rounded bg-slate-900 border border-slate-800 text-slate-300">
              API: {pollStatus.quota.used}/{pollStatus.quota.monthly_limit}
            </span>
          )}
        </div>

        {onPollNow && trackers.some((t) => t.status === 'ACTIVE') && (
          <button
            type="button"
            disabled={isBusy}
            onClick={() => onPollNow()}
            className="inline-flex items-center space-x-1 px-2.5 py-1 rounded-lg bg-sky-950/80 hover:bg-sky-900/80 border border-cyan-500/35 text-cyan-300 text-[10px] font-bold transition disabled:opacity-50"
          >
            <RefreshCw className={`w-3 h-3 ${isBusy ? 'animate-spin' : ''}`} />
            <span>POLL NOW</span>
          </button>
        )}
      </div>

      {pollStatus?.quota_paused && (
        <div className="flex items-start space-x-1.5 px-2.5 py-1.5 rounded-lg bg-amber-950/40 border border-amber-700/40 text-amber-300 text-[10px]">
          <AlertTriangle className="w-3.5 h-3.5 flex-shrink-0 mt-0.5" />
          <span>
            Background polling paused{pollStatus.quota_pause_reason ? `: ${pollStatus.quota_pause_reason}` : '.'}
          </span>
        </div>
      )}

      {trackers.length === 0 ? (
        <div className="text-[11px] text-slate-400 py-1">
          No active flight trackers. Ask Orion to track a route or click &ldquo;Track a flight&rdquo;.
        </div>
      ) : (
        <div className="space-y-2">
          {trackers.map((t) => {
            const safeUrl = isSafeGoogleFlightsUrl(t.best_page_url) ? t.best_page_url : null;
            const dateLabel =
              t.mode === 'flexible'
                ? `${t.window_start} → ${t.window_end}${t.trip_days ? ` (${t.trip_days}d)` : ' (1-way)'}`
                : `${t.date}${t.return_date ? ` → ${t.return_date}` : ' (1-way)'}`;

            return (
              <div
                key={t.id}
                className="rounded-lg bg-slate-900/75 border border-slate-800/90 p-2.5 space-y-1.5"
              >
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center space-x-1.5">
                      <BellRing className="w-3 h-3 text-cyan-400 flex-shrink-0" />
                      <span className="font-bold text-slate-100 truncate">
                        {t.origin} → {t.destination}
                      </span>
                      <span
                        className={`text-[9px] px-1.5 py-0.5 rounded uppercase ${
                          t.status === 'ACTIVE'
                            ? 'bg-emerald-950/60 text-emerald-300 border border-emerald-700/40'
                            : 'bg-slate-800 text-slate-400'
                        }`}
                      >
                        {t.mode}
                      </span>
                    </div>
                    <div className="text-[10px] text-slate-400 mt-0.5">{dateLabel}</div>
                  </div>

                  <div className="text-right flex-shrink-0">
                    <div className="text-xs font-bold text-cyan-300">
                      ${t.lowest_seen_price} <span className="text-[10px]">{t.currency}</span>
                    </div>
                    {t.price_drop_total > 0 ? (
                      <div className="inline-flex items-center space-x-0.5 text-[10px] text-emerald-400">
                        <TrendingDown className="w-2.5 h-2.5" />
                        <span>-${t.price_drop_total}</span>
                      </div>
                    ) : (
                      <div className="text-[10px] text-slate-500">Base: ${t.baseline_price}</div>
                    )}
                  </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2 pt-1 text-[10px] text-slate-400">
                  <span className="inline-flex items-center gap-1.5 min-w-0">
                    <span className="truncate">
                      {t.best_airline}
                      {t.best_date ? ` · Best: ${t.best_date}` : ''}
                      {t.carry_on || t.checked_bags ? ` · ${t.carry_on}CO/${t.checked_bags}CHK` : ''}
                    </span>
                    {t.baggage_note && (
                      <span
                        className="inline-flex items-center space-x-0.5 px-1.5 py-0.5 rounded bg-amber-950/50 border border-amber-700/40 text-amber-300 text-[9px] flex-shrink-0"
                        title={t.baggage_note}
                      >
                        <AlertTriangle className="w-2.5 h-2.5 flex-shrink-0" />
                        <span className="truncate max-w-[160px]">{t.baggage_note}</span>
                      </span>
                    )}
                  </span>

                  <div className="flex items-center space-x-1.5">
                    {safeUrl && (
                      <a
                        href={safeUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center space-x-1 px-2 py-0.5 rounded bg-slate-800 hover:bg-slate-700 text-cyan-300 transition"
                      >
                        <span>Flights</span>
                        <ExternalLink className="w-2.5 h-2.5" />
                      </a>
                    )}
                    {onCancelTracker && t.status === 'ACTIVE' && (
                      <button
                        type="button"
                        disabled={isBusy}
                        onClick={() => onCancelTracker(t.id)}
                        className="inline-flex items-center space-x-1 px-2 py-0.5 rounded bg-rose-950/50 hover:bg-rose-900/60 border border-rose-700/40 text-rose-300 transition disabled:opacity-50"
                        title={`Stop tracker ${t.id}`}
                      >
                        <Square className="w-2.5 h-2.5" />
                        <span>Stop</span>
                      </button>
                    )}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
