import React, { useState } from 'react';
import {
  Plane,
  ExternalLink,
  Calendar,
  ChevronDown,
  ChevronUp,
  Luggage,
  Clock,
  AlertTriangle,
  Tag,
  Copy,
  Check,
} from 'lucide-react';
import { FlightSearchCardData } from '../types/orion';
import { getSafeDiscountLinks, getValidDiscounts } from '../utils/flightDiscounts';

interface FlightResultCardProps {
  data: FlightSearchCardData;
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

function buildGoogleFlightsDateUrl(
  origin: string,
  destination: string,
  date: string,
  returnDate?: string | null,
  tripType?: string,
  currency: string = 'CAD'
): string {
  const isOneWay = tripType === 'one_way' || !returnDate;
  const q = isOneWay
    ? `One way flights from ${origin} to ${destination} on ${date}`
    : `Flights from ${origin} to ${destination} on ${date} returning ${returnDate}`;
  const params = new URLSearchParams({
    q,
    curr: currency || 'CAD',
    gl: 'CA',
    hl: 'en',
  });
  return `https://www.google.ca/travel/flights?${params.toString()}`;
}

export const FlightResultCard: React.FC<FlightResultCardProps> = ({ data }) => {
  const validDiscounts = getValidDiscounts(data.discounts);
  const [expanded, setExpanded] = useState(false);
  const [discountsExpanded, setDiscountsExpanded] = useState(() => validDiscounts.length > 0);
  const [copiedCode, setCopiedCode] = useState<string | null>(null);

  const origin = data.route?.origin || String(data.search_params?.origin || 'Origin');
  const destination = data.route?.destination || String(data.search_params?.destination || 'Destination');
  const best = data.best_option;
  const currency = data.price_band?.currency || String(data.search_params?.currency || 'CAD');
  const bookingUrl = best?.page_url || data.page_url;
  const validBookingUrl = isSafeGoogleFlightsUrl(bookingUrl) ? bookingUrl : null;
  const carryOn = Number(data.search_params?.carry_on || 0);
  const checkedBags = Number(data.search_params?.checked_bags || 0);
  const baggageNote = data.route?.baggage_note;
  const tripType = String(data.search_params?.trip_type || 'round_trip');
  const tripDays = data.search_params?.trip_days ? Number(data.search_params.trip_days) : null;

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

  const stopsLabel = (stops?: number) => {
    if (stops === undefined || stops === null) return '';
    if (stops === 0) return 'Nonstop';
    return `${stops} stop${stops > 1 ? 's' : ''}`;
  };

  return (
    <div className="mt-2.5 rounded-xl bg-slate-950/90 border border-cyan-500/30 p-3 space-y-2.5 text-xs font-mono">
      {/* Route + Verified Fare Header */}
      <div className="flex items-start justify-between gap-2">
        <div className="space-y-0.5 min-w-0">
          <div className="flex items-center space-x-1.5 text-cyan-300 font-bold">
            <Plane className="w-3.5 h-3.5 flex-shrink-0" />
            <span className="truncate">
              {origin} → {destination}
            </span>
            <span className="text-[10px] px-1.5 py-0.5 rounded bg-sky-950/80 border border-sky-800/60 text-sky-300 uppercase">
              {tripType === 'one_way' ? 'One-way' : tripDays ? `${tripDays}d RT` : 'Round-trip'}
            </span>
          </div>
          {best?.date && (
            <div className="flex items-center space-x-1 text-[11px] text-slate-400">
              <Calendar className="w-3 h-3 text-slate-500 flex-shrink-0" />
              <span>
                {best.date}
                {best.return_date ? ` → ${best.return_date}` : ''}
              </span>
            </div>
          )}
        </div>

        {best?.price && (
          <div className="text-right flex-shrink-0">
            <div className="text-sm font-bold text-emerald-400">
              {best.price} <span className="text-[10px] text-emerald-300/80">{currency}</span>
            </div>
            {best.airline && (
              <div className="text-[10px] text-slate-400 truncate max-w-[140px]">{best.airline}</div>
            )}
          </div>
        )}
      </div>

      {/* Meta Pills: Stops, Duration, Bags, Price Band */}
      <div className="flex flex-wrap gap-1.5 text-[10px]">
        {best && (best.duration || best.stops !== undefined) && (
          <span className="inline-flex items-center space-x-1 px-2 py-0.5 rounded-md bg-slate-900 border border-slate-800 text-slate-300">
            <Clock className="w-2.5 h-2.5 text-cyan-400" />
            <span>
              {[best.duration, stopsLabel(best.stops)].filter(Boolean).join(' · ')}
            </span>
          </span>
        )}
        <span className="inline-flex items-center space-x-1 px-2 py-0.5 rounded-md bg-slate-900 border border-slate-800 text-slate-300">
          <Luggage className="w-2.5 h-2.5 text-cyan-400" />
          <span>
            {carryOn || checkedBags
              ? `${carryOn ? `${carryOn} carry-on` : ''}${carryOn && checkedBags ? ', ' : ''}${checkedBags ? `${checkedBags} checked` : ''}`
              : 'Base fare (0 bags)'}
          </span>
        </span>
        {data.price_band && (
          <span className="inline-flex items-center px-2 py-0.5 rounded-md bg-cyan-950/40 border border-cyan-800/40 text-cyan-200">
            Low band: ${data.price_band.min}–${data.price_band.low_ceiling} {currency}
          </span>
        )}
        {baggageNote && (
          <span className="inline-flex items-center space-x-1 px-2 py-0.5 rounded-md bg-amber-950/50 border border-amber-700/40 text-amber-300">
            <AlertTriangle className="w-2.5 h-2.5 flex-shrink-0" />
            <span>{baggageNote}</span>
          </span>
        )}
      </div>

      {/* 3-Range Window Breakdown (Beginning / Mid / End) */}
      {data.price_ranges && data.price_ranges.length > 0 && (
        <div className="space-y-1.5 pt-1 border-t border-slate-800/70">
          <div className="text-[10px] uppercase tracking-wider text-slate-500">
            3-Range Window Prices
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5">
            {data.price_ranges.map((bucket) => {
              const isSelected = Boolean(
                bucket.selected || (data.preferred_window && bucket.bucket === data.preferred_window)
              );
              const hasFares = bucket.min_price !== null && bucket.max_price !== null;
              return (
                <div
                  key={bucket.bucket}
                  className={`rounded-lg px-2 py-1.5 border space-y-0.5 ${
                    isSelected
                      ? 'bg-cyan-950/50 border-cyan-500/60 text-cyan-200'
                      : 'bg-slate-900/70 border-slate-800/80 text-slate-300'
                  }`}
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="font-bold text-[11px]">{bucket.label}</span>
                    {isSelected && (
                      <span className="text-[9px] px-1 py-0.5 rounded bg-cyan-500/20 border border-cyan-400/40 text-cyan-200 uppercase">
                        Selected
                      </span>
                    )}
                  </div>
                  <div className={`text-[11px] font-bold ${hasFares ? 'text-emerald-300' : 'text-slate-500'}`}>
                    {hasFares ? `$${bucket.min_price}–$${bucket.max_price} ${currency}` : 'No fares'}
                  </div>
                  <div className="text-[10px] text-slate-400 truncate">
                    {bucket.best_date
                      ? `Best: ${bucket.best_date}${bucket.best_return_date ? ` → ${bucket.best_return_date}` : ''}`
                      : `${bucket.start_date} → ${bucket.end_date}`}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* Expandable Runner-Up Dates & Top Options */}
      {((data.top_dates && data.top_dates.length > 0) || (data.top_options && data.top_options.length > 0)) && (
        <div>
          <button
            type="button"
            onClick={() => setExpanded((prev) => !prev)}
            className="flex items-center space-x-1 text-[11px] text-sky-400 hover:text-cyan-300 transition"
          >
            {expanded ? <ChevronUp className="w-3.5 h-3.5" /> : <ChevronDown className="w-3.5 h-3.5" />}
            <span>{expanded ? 'Hide details' : 'Show cheapest dates & flight options'}</span>
          </button>

          {expanded && (
            <div className="mt-2 pt-2 border-t border-slate-800/80 space-y-2">
              {data.top_dates && data.top_dates.length > 0 && (
                <div className="space-y-1">
                  <div className="text-[10px] uppercase tracking-wider text-slate-500">Top Window Dates</div>
                  <div className="grid grid-cols-1 gap-1">
                    {data.top_dates.map((d, idx) => {
                      const dateUrl = buildGoogleFlightsDateUrl(
                        origin,
                        destination,
                        d.date,
                        d.return_date,
                        tripType,
                        currency
                      );
                      return (
                        <a
                          key={`${d.date}-${idx}`}
                          href={dateUrl}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="flex items-center justify-between px-2 py-1 rounded bg-slate-900/70 hover:bg-slate-800/80 border border-slate-800/70 hover:border-cyan-500/40 text-[11px] transition"
                        >
                          <span className="text-slate-300">
                            {d.date}
                            {d.return_date ? ` → ${d.return_date}` : ''}
                          </span>
                          <span className="inline-flex items-center space-x-1 text-cyan-300 font-bold">
                            <span>~${d.grid_price} {currency}</span>
                            <ExternalLink className="w-2.5 h-2.5 opacity-80" />
                          </span>
                        </a>
                      );
                    })}
                  </div>
                </div>
              )}

              {data.top_options && data.top_options.length > 0 && (
                <div className="space-y-1">
                  <div className="text-[10px] uppercase tracking-wider text-slate-500">Top Flight Options</div>
                  <div className="space-y-1">
                    {data.top_options.slice(0, 4).map((opt, idx) => (
                      <div
                        key={`${opt.airline}-${idx}`}
                        className="flex items-center justify-between gap-2 px-2 py-1.5 rounded bg-slate-900/70 border border-slate-800/70 text-[11px]"
                      >
                        <div className="min-w-0">
                          <div className="text-slate-200 truncate">{opt.airline}</div>
                          <div className="text-[10px] text-slate-400">
                            {opt.departure} → {opt.arrival} · {opt.duration} · {stopsLabel(opt.stops)}
                          </div>
                        </div>
                        <span className="text-emerald-300 font-bold flex-shrink-0">{opt.price}</span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}

      {/* Get Coupon & Verified Airline Discounts */}
      <div className="pt-1 border-t border-slate-800/70">
        <button
          type="button"
          onClick={() => setDiscountsExpanded((prev) => !prev)}
          className={`inline-flex items-center space-x-1.5 px-2.5 py-1 rounded-lg border text-[11px] font-bold transition ${
            validDiscounts.length > 0
              ? 'bg-emerald-950/60 hover:bg-emerald-900/70 border-emerald-600/50 text-emerald-300'
              : 'bg-slate-900/80 hover:bg-slate-800/80 border-slate-700/70 text-slate-300'
          }`}
        >
          <Tag className="w-3 h-3" />
          <span>
            Get Coupon{validDiscounts.length > 0 ? ` (${validDiscounts.length})` : ''}
          </span>
          {discountsExpanded ? (
            <ChevronUp className="w-3.5 h-3.5" />
          ) : (
            <ChevronDown className="w-3.5 h-3.5" />
          )}
        </button>

        {discountsExpanded && (
          <div className="mt-2 space-y-1.5">
            {validDiscounts.length === 0 ? (
              <div className="rounded-lg bg-slate-900/60 border border-slate-800/80 p-2 text-[11px] text-slate-400">
                No verified coupon links cached for this carrier yet — refresh/poll or check airline site directly.
              </div>
            ) : (
              validDiscounts.map((d, idx) => {
                const { officialUrl, couponUrl } = getSafeDiscountLinks(d);
                return (
                  <div
                    key={`${d.carrier}-${d.program_name}-${idx}`}
                    className="rounded-lg bg-slate-900/75 border border-slate-800/80 p-2 space-y-1 text-[11px]"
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

                    <div className="text-[10px] text-slate-300">{d.summary}</div>
                    <div className="text-[10px] text-slate-500">{d.eligibility}</div>

                    <div className="flex flex-wrap items-center gap-2 pt-0.5 text-[10px]">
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

      {/* Safe External Booking Link */}
      {validBookingUrl && (
        <div className="pt-1">
          <a
            href={validBookingUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center space-x-1.5 px-3 py-1.5 rounded-lg bg-cyan-500/15 hover:bg-cyan-500/25 border border-cyan-400/40 text-cyan-300 text-[11px] font-bold transition"
          >
            <span>Open on Google Flights</span>
            <ExternalLink className="w-3 h-3" />
          </a>
        </div>
      )}
    </div>
  );
};
