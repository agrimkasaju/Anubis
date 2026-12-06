import React from 'react';
import { ExternalLink, Globe, Link2 } from 'lucide-react';
import { WebLinkItem } from '../types/orion';

interface WebLinksCardProps {
  links: WebLinkItem[];
  query?: string;
  primaryLabel?: string;
  isNoiro?: boolean;
}

function isSafeHttpUrl(url?: string | null): url is string {
  if (!url) return false;
  try {
    const parsed = new URL(url.trim());
    return parsed.protocol === 'http:' || parsed.protocol === 'https:';
  } catch {
    return false;
  }
}

export const WebLinksCard: React.FC<WebLinksCardProps> = ({
  links,
  query,
  primaryLabel = 'Direct Link',
  isNoiro = false,
}) => {
  const safeLinks = (links || []).filter((item) => isSafeHttpUrl(item?.url));
  if (safeLinks.length === 0) return null;

  const [primary, ...others] = safeLinks;

  const borderClass = isNoiro ? 'border-rose-500/35' : 'border-cyan-500/30';
  const badgeClass = isNoiro
    ? 'bg-rose-950/70 text-rose-300 border-rose-500/40'
    : 'bg-cyan-950/60 text-cyan-300 border-cyan-500/40';
  const primaryBtnClass = isNoiro
    ? 'bg-rose-950/45 hover:bg-rose-900/55 border-rose-500/40 hover:border-rose-400/70'
    : 'bg-cyan-950/40 hover:bg-cyan-900/50 border-cyan-500/35 hover:border-cyan-400/70';
  const accentTextClass = isNoiro ? 'text-rose-300' : 'text-cyan-300';

  return (
    <div className={`mt-2.5 rounded-xl bg-slate-950/90 border ${borderClass} p-3 space-y-2 text-xs font-mono`}>
      <div className="flex items-center justify-between gap-2">
        <span className={`inline-flex items-center space-x-1 px-1.5 py-0.5 rounded border text-[9px] font-bold uppercase tracking-wider ${badgeClass}`}>
          <Link2 className="w-2.5 h-2.5" />
          <span>{primaryLabel}</span>
        </span>
        {query && (
          <span className="text-[10px] text-slate-500 truncate max-w-[180px]" title={query}>
            {query}
          </span>
        )}
      </div>

      {/* Prominent Top Link */}
      <a
        href={primary.url}
        target="_blank"
        rel="noopener noreferrer"
        className={`block rounded-lg border p-2.5 transition ${primaryBtnClass}`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0 space-y-0.5">
            <div className={`font-bold text-[11px] leading-snug break-words ${accentTextClass}`}>
              {primary.title || primary.domain || primary.url}
            </div>
            {primary.domain && (
              <div className="inline-flex items-center space-x-1 text-[10px] text-slate-400">
                <Globe className="w-2.5 h-2.5 flex-shrink-0" />
                <span className="truncate">{primary.domain}</span>
              </div>
            )}
          </div>
          <ExternalLink className={`w-3.5 h-3.5 flex-shrink-0 mt-0.5 ${accentTextClass}`} />
        </div>
        {primary.snippet && (
          <p className="mt-1.5 text-[10px] text-slate-400 line-clamp-2 leading-relaxed">
            {primary.snippet}
          </p>
        )}
      </a>

      {/* Additional Verified Sources */}
      {others.length > 0 && (
        <div className="space-y-1 pt-0.5">
          {others.map((item) => (
            <a
              key={item.url}
              href={item.url}
              target="_blank"
              rel="noopener noreferrer"
              className="flex items-center justify-between gap-2 px-2 py-1.5 rounded-lg bg-slate-900/75 hover:bg-slate-800/85 border border-slate-800/80 text-[10px] transition group"
            >
              <div className="min-w-0 flex items-center space-x-1.5">
                <Globe className="w-2.5 h-2.5 text-slate-500 flex-shrink-0" />
                <span className="text-slate-300 group-hover:text-white truncate">
                  {item.title || item.url}
                </span>
                {item.domain && (
                  <span className="text-slate-500 flex-shrink-0">({item.domain})</span>
                )}
              </div>
              <ExternalLink className={`w-2.5 h-2.5 flex-shrink-0 ${accentTextClass}`} />
            </a>
          ))}
        </div>
      )}
    </div>
  );
};
