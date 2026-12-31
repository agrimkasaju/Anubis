import React, { useState } from 'react';
import {
  BellRing,
  ExternalLink,
  RefreshCw,
  Square,
  Clock,
  TrendingDown,
  AlertTriangle,
  Tag,
  Copy,
  Check,
} from 'lucide-react';
import { FlightPollStatus, FlightTrackerItem } from '../types/orion';
import { getSafeDiscountLinks, getValidDiscounts } from '../utils/flightDiscounts';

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
  const [expandedCouponIds, setExpandedCouponIds] = useState<Record<string, boolean>>({});
  const [copiedCode, setCopiedCode] = useState<string | null>(null);

  const toggleCoupons = (trackerId: string) => {
    setExpandedCouponIds((prev) => ({ ...prev, [trackerId]: !prev[trackerId] }));
  };

  const handleCopyPromo = async (code: string) => {
    try {
      if (navigator?.clipboard?.writeText) {
        await navigator.clipboard.writeText(code);
        setCopiedCode(code);
        window.setTimeout(() => {
          setCopiedCode((prev) => (prev === code ? null : prev));
        }, 1800);
      }
    } catch {
      // Clipboard API can reject on non-HTTPS LAN/Tailscale sessions.
    }
  };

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
            const validDiscounts = getValidDiscounts(t.discounts);
            const couponsOpen = Boolean(expandedCouponIds[t.id]);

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

                {t.price_ranges && t.price_ranges.length > 0 && (
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5 pt-1">
                    {t.price_ranges.map((bucket) => {
                      const isSelected = Boolean(
                        bucket.selected || (t.preferred_window && bucket.bucket === t.preferred_window)
                      );
                      const hasFares = bucket.min_price !== null && bucket.max_price !== null;
                      return (
                        <div
                          key={bucket.bucket}
                          className={`rounded-md px-2 py-1 border space-y-0.5 ${
                            isSelected
                              ? 'bg-cyan-950/50 border-cyan-500/60 text-cyan-200'
                              : 'bg-slate-950/70 border-slate-800/80 text-slate-300'
                          }`}
                        >
                          <div className="flex items-center justify-between gap-1">
                            <span className="text-[10px] font-bold">{bucket.label}</span>
                            {isSelected && (
                              <span className="text-[8px] px-1 py-0.5 rounded bg-cyan-500/20 border border-cyan-400/40 text-cyan-200 uppercase">
                                Selected
                              </span>
                            )}
                          </div>
                          <div
                            className={`text-[10px] font-bold ${
                              hasFares ? 'text-emerald-300' : 'text-slate-500'
                            }`}
                          >
                            {hasFares
                              ? `$${bucket.min_price}–$${bucket.max_price} ${t.currency}`
                              : 'No fares'}
                          </div>
                          {bucket.best_date && (
                            <div className="text-[9px] text-slate-400 truncate">
                              Best: {bucket.best_date}
                              {bucket.best_return_date ? ` → ${bucket.best_return_date}` : ''}
                            </div>
                          )}
                        </div>
                      );
                    })}
                  </div>
                )}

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
                    <button
                      type="button"
                      onClick={() => toggleCoupons(t.id)}
                      className={`inline-flex items-center space-x-1 px-2 py-0.5 rounded border transition ${
                        validDiscounts.length > 0
                          ? 'bg-emerald-950/60 hover:bg-emerald-900/70 border-emerald-700/50 text-emerald-300'
                          : 'bg-slate-800 hover:bg-slate-700 border-slate-700 text-slate-300'
                      }`}
                    >
                      <Tag className="w-2.5 h-2.5" />
                      <span>
                        Get Coupon{validDiscounts.length > 0 ? ` (${validDiscounts.length})` : ''}
                      </span>
                    </button>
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

                {couponsOpen && (
                  <div className="mt-1.5 pt-1.5 border-t border-slate-800/80 space-y-1.5">
                    {validDiscounts.length === 0 ? (
                      <div className="rounded-md bg-slate-950/70 border border-slate-800/80 p-2 text-[10px] text-slate-400">
                        No verified coupon links cached for this carrier yet — refresh/poll or check airline site directly.
                      </div>
                    ) : (
                      validDiscounts.map((d, idx) => {
                        const { officialUrl, couponUrl } = getSafeDiscountLinks(d);
                        return (
                          <div
                            key={`${t.id}-${d.carrier}-${d.program_name}-${idx}`}
                            className="rounded-md bg-slate-950/75 border border-slate-800/80 p-2 space-y-1 text-[10px]"
                          >
                            <div className="flex flex-wrap items-center justify-between gap-1.5">
                              <div className="flex items-center space-x-1.5 min-w-0">
                                <span className="font-bold text-slate-200 truncate">{d.program_name}</span>
                                <span className="text-[9px] px-1.5 py-0.5 rounded bg-slate-800 text-cyan-300 uppercase">
                                  {d.category.replace('_', ' ')}
                                </span>
                              </div>

                              {d.promo_code && (
                                <button
                                  type="button"
                                  onClick={() => handleCopyPromo(d.promo_code!)}
                                  className="inline-flex items-center space-x-1 px-2 py-0.5 rounded bg-emerald-950/60 hover:bg-emerald-900/70 border border-emerald-700/40 text-emerald-300 text-[10px] font-bold transition"
                                  title={`Copy promo code ${d.promo_code}`}
                                >
                                  <span>{d.promo_code}</span>
                                  {copiedCode === d.promo_code ? (
                                    <Check className="w-2.5 h-2.5" />
                                  ) : (
                                    <Copy className="w-2.5 h-2.5" />
                                  )}
                                </button>
                              )}
                            </div>

                            <div className="text-slate-300">{d.summary}</div>
                            <div className="text-slate-500">{d.eligibility}</div>

                            <div className="flex flex-wrap items-center gap-2 pt-0.5">
                              {officialUrl && (
                                <a
                                  href={officialUrl}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="inline-flex items-center space-x-1 px-2 py-0.5 rounded bg-cyan-950/60 hover:bg-cyan-900/70 border border-cyan-700/40 text-cyan-300 transition"
                                >
                                  <span>Official</span>
                                  <ExternalLink className="w-2.5 h-2.5" />
                                </a>
                              )}
                              {couponUrl && (
                                <a
                                  href={couponUrl}
                                  target="_blank"
                                  rel="noopener noreferrer"
                                  className="inline-flex items-center space-x-1 px-2 py-0.5 rounded bg-emerald-950/60 hover:bg-emerald-900/70 border border-emerald-700/40 text-emerald-300 transition"
                                >
                                  <span>Get Coupon (SimplyCodes)</span>
                                  <ExternalLink className="w-2.5 h-2.5" />
                                </a>
                              )}
                            </div>
                          </div>
                        );
                      })
                    )}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
};
