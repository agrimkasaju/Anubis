import React, { useState, useEffect, useCallback } from 'react';
import { createPortal } from 'react-dom';
import {
  History,
  CheckCircle2,
  SkipForward,
  Trash2,
  RotateCcw,
  ExternalLink,
  FileText,
  Mail,
  Files,
  Search,
  Eye,
  Maximize2,
  X,
  RefreshCw,
  Sparkles,
  Inbox,
  Calendar,
  Download,
  Loader2,
  Upload,
  Copy,
  Check,
  Code2,
  Users,
  ChevronDown,
  ChevronUp,
} from 'lucide-react';
import { JobHistoryItem, JobContactsResponse } from '../types/orion';
import {
  fetchJobHistory,
  removeJobHistory,
  reapplyJob,
  getJobPdfUrl,
  downloadPdfFile,
  syncJobCalendar,
  pullJobCalendar,
  fetchRawAppliedJobs,
  importRawAppliedJobs,
  fetchJobContacts,
  retrySimplifyUpload,
} from '../api/client';

interface JobHistoryCardProps {
  onHistoryChange?: () => void;
}

export const JobHistoryCard: React.FC<JobHistoryCardProps> = ({ onHistoryChange }) => {
  const [activeTab, setActiveTab] = useState<'applied' | 'skipped'>('applied');
  const [appliedJobs, setAppliedJobs] = useState<JobHistoryItem[]>([]);
  const [skippedJobs, setSkippedJobs] = useState<JobHistoryItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [filterQuery, setFilterQuery] = useState('');
  const [feedback, setFeedback] = useState<string | null>(null);
  const [previewPdfUrl, setPreviewPdfUrl] = useState<string | null>(null);
  const [previewPdfFilename, setPreviewPdfFilename] = useState<string>('archived_document.pdf');
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const [actionLoadingKey, setActionLoadingKey] = useState<string | null>(null);

  useEffect(() => {
    if (previewPdfUrl) {
      document.body.style.overflow = 'hidden';
    } else {
      document.body.style.overflow = '';
    }
    return () => {
      document.body.style.overflow = '';
    };
  }, [previewPdfUrl]);
  const [syncingCalendar, setSyncingCalendar] = useState(false);
  const [pullingCalendar, setPullingCalendar] = useState(false);
  const [showJsonModal, setShowJsonModal] = useState(false);
  const [rawJsonText, setRawJsonText] = useState('');
  const [copied, setCopied] = useState(false);
  const [importingJson, setImportingJson] = useState(false);
  const [expandedJobKey, setExpandedJobKey] = useState<string | null>(null);
  const [contactsCache, setContactsCache] = useState<Record<string, JobContactsResponse>>({});
  const [contactsLoadingKey, setContactsLoadingKey] = useState<string | null>(null);
  const [contactsError, setContactsError] = useState<Record<string, string>>({});
  const [copiedEmail, setCopiedEmail] = useState<string | null>(null);
  const [retryingSimplifyKey, setRetryingSimplifyKey] = useState<string | null>(null);

  const handleRetrySimplify = async (job: JobHistoryItem) => {
    if (!job.resume_pdf) return;
    setRetryingSimplifyKey(job.job_key);
    try {
      const res = await retrySimplifyUpload({
        job_key: job.job_key,
        resume_pdf: job.resume_pdf,
      });
      setFeedback(res.message || (res.ok ? `Uploaded ${job.company} resume to Simplify.` : 'Simplify upload failed.'));
      await loadHistory();
      setTimeout(() => setFeedback(null), 4000);
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Simplify upload failed');
      setTimeout(() => setFeedback(null), 4000);
    } finally {
      setRetryingSimplifyKey(null);
    }
  };

  const loadContactsForJob = async (job: JobHistoryItem, forceRefresh = false) => {
    setContactsLoadingKey(job.job_key);
    setContactsError((prev) => {
      const next = { ...prev };
      delete next[job.job_key];
      return next;
    });
    try {
      const res = await fetchJobContacts(job.job_key, forceRefresh);
      setContactsCache((prev) => ({ ...prev, [job.job_key]: res }));
      setAppliedJobs((prev) =>
        prev.map((item) =>
          item.job_key === job.job_key
            ? {
                ...item,
                company_domain: res.company_domain,
                outreach_cached_at: res.outreach_cached_at,
                outreach_schema_version: res.outreach_schema_version ?? 2,
                outreach_emails: res.outreach_emails,
                contacts: res.contacts,
              }
            : item
        )
      );
    } catch (err: unknown) {
      setContactsError((prev) => ({
        ...prev,
        [job.job_key]: err instanceof Error ? err.message : 'Failed to fetch contacts',
      }));
    } finally {
      setContactsLoadingKey(null);
    }
  };

  const handleToggleExpandJob = (job: JobHistoryItem) => {
    if (activeTab !== 'applied') return;
    if (expandedJobKey === job.job_key) {
      setExpandedJobKey(null);
      return;
    }
    setExpandedJobKey(job.job_key);
    const cachedEntry = contactsCache[job.job_key];
    const hasFreshCache =
      ((cachedEntry?.outreach_schema_version ?? 1) >= 2 && (cachedEntry?.contacts?.length ?? 0) > 0) ||
      (job.outreach_cached_at != null &&
        (job.outreach_schema_version ?? 1) >= 2 &&
        (job.contacts?.length ?? 0) > 0);
    if (!hasFreshCache && contactsLoadingKey !== job.job_key) {
      loadContactsForJob(job, false);
    }
  };

  const handleCopyEmail = async (email: string) => {
    try {
      await navigator.clipboard.writeText(email);
      setCopiedEmail(email);
      setTimeout(() => setCopiedEmail(null), 1500);
    } catch {
      // Ignore clipboard errors
    }
  };

  const handleCalendarPush = async () => {
    setSyncingCalendar(true);
    try {
      const res = await syncJobCalendar();
      setFeedback(res.message || 'Synced to single Google Calendar event!');
      setTimeout(() => setFeedback(null), 5000);
      await loadHistory();
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Calendar sync failed');
      setTimeout(() => setFeedback(null), 4000);
    } finally {
      setSyncingCalendar(false);
    }
  };

  const handleCalendarPull = async () => {
    setPullingCalendar(true);
    try {
      const res = await pullJobCalendar();
      setFeedback(res.message || 'Pulled applied jobs from Google Calendar event!');
      setTimeout(() => setFeedback(null), 5000);
      await loadHistory();
      if (onHistoryChange) onHistoryChange();
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Calendar pull failed');
      setTimeout(() => setFeedback(null), 4000);
    } finally {
      setPullingCalendar(false);
    }
  };

  const handleOpenJsonModal = async () => {
    setShowJsonModal(true);
    try {
      const data = await fetchRawAppliedJobs();
      setRawJsonText(JSON.stringify(data.applied_keys, null, 2));
    } catch {
      setRawJsonText('[]');
    }
  };

  const handleCopyJson = async () => {
    try {
      await navigator.clipboard.writeText(rawJsonText);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Fallback
    }
  };

  const handleImportJson = async () => {
    if (!rawJsonText.trim()) return;
    setImportingJson(true);
    try {
      const res = await importRawAppliedJobs(rawJsonText);
      setFeedback(res.message || 'Successfully imported applied jobs!');
      setShowJsonModal(false);
      await loadHistory();
      if (onHistoryChange) onHistoryChange();
      setTimeout(() => setFeedback(null), 4000);
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Import failed');
      setTimeout(() => setFeedback(null), 4000);
    } finally {
      setImportingJson(false);
    }
  };

  const loadHistory = useCallback(async () => {
    setLoading(true);
    try {
      const data = await fetchJobHistory();
      setAppliedJobs(data.applied || []);
      setSkippedJobs(data.skipped || []);
    } catch {
      // Ignore poll error if unauthed
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadHistory();
    const interval = setInterval(loadHistory, 15000);
    return () => clearInterval(interval);
  }, [loadHistory]);

  const handleRemove = async (job: JobHistoryItem) => {
    setActionLoadingKey(job.job_key);
    try {
      await removeJobHistory(job.job_key);
      setFeedback(`"${job.company}" removed from history (unlocked for reapplication).`);
      await loadHistory();
      if (onHistoryChange) onHistoryChange();
      setTimeout(() => setFeedback(null), 3000);
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Failed to remove job');
      setTimeout(() => setFeedback(null), 3000);
    } finally {
      setActionLoadingKey(null);
    }
  };

  const handleReapply = async (job: JobHistoryItem) => {
    setActionLoadingKey(job.job_key);
    try {
      const res = await reapplyJob({
        job_key: job.job_key,
        company: job.company,
        title: job.title,
        apply_url: job.apply_url,
      });
      setFeedback(res.message || `Reapplication queued for ${job.company}!`);
      await loadHistory();
      if (onHistoryChange) onHistoryChange();
      setTimeout(() => setFeedback(null), 4000);
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Failed to trigger reapplication');
      setTimeout(() => setFeedback(null), 3000);
    } finally {
      setActionLoadingKey(null);
    }
  };

  const formatJobTime = (timestamp: number) => {
    if (!timestamp) return '';
    const now = Date.now() / 1000;
    const diff = now - timestamp;
    if (diff < 60) return 'Just now';
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    if (diff < 86400 * 7) return `${Math.floor(diff / 86400)}d ago`;
    const d = new Date(timestamp * 1000);
    return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
  };

  const openPreview = (pdfFile: string, companyName?: string, docType: string = 'document') => {
    const url = getJobPdfUrl(pdfFile);
    const companyClean = (companyName || 'Job').replace(/[^a-zA-Z0-9_-]/g, '_');
    const fileClean = pdfFile.split('/').pop() || `${docType}.pdf`;
    setPreviewPdfFilename(`${companyClean}_${fileClean}`);
    setPreviewPdfUrl(url);
  };

  const handleDownloadPdf = async () => {
    if (!previewPdfUrl || downloadingPdf) return;
    setDownloadingPdf(true);
    try {
      await downloadPdfFile(previewPdfUrl, previewPdfFilename);
    } catch (err: unknown) {
      console.error('Save PDF error:', err);
    } finally {
      setDownloadingPdf(false);
    }
  };

  // Filter current tab list
  const currentList = activeTab === 'applied' ? appliedJobs : skippedJobs;
  const filteredList = currentList.filter((item) => {
    if (!filterQuery.trim()) return true;
    const q = filterQuery.toLowerCase();
    return (
      item.company.toLowerCase().includes(q) ||
      item.title.toLowerCase().includes(q) ||
      item.job_key.toLowerCase().includes(q)
    );
  });

  return (
    <>
      <section className="nexus-glass rounded-2xl p-4 md:p-5 flex flex-col space-y-4">
        {/* Header & Controls */}
        <div className="flex flex-col space-y-3 pb-3 border-b border-sky-900/30">
          {/* Top Row: Title + Quick Action Utility Buttons */}
          <div className="flex items-center justify-between gap-2">
            <div className="flex items-center space-x-2 min-w-0">
              <History className="w-4 h-4 text-cyan-400 shrink-0" />
              <h2 className="text-xs md:text-sm font-bold font-mono tracking-wider text-slate-200 uppercase truncate">
                Job Queue & History
              </h2>
            </div>

            {/* Quick Action Buttons */}
            <div className="flex items-center space-x-1.5 shrink-0">
              <button
                type="button"
                onClick={handleCalendarPush}
                disabled={syncingCalendar || pullingCalendar || loading}
                className="flex items-center space-x-1 p-1.5 sm:px-2.5 sm:py-1.5 rounded-lg bg-emerald-950/60 hover:bg-emerald-900/60 text-emerald-300 border border-emerald-800/40 text-xs font-mono transition disabled:opacity-50"
                title="Push applied_jobs.json to Google Calendar event in copy-pastable format"
              >
                <Calendar className={`w-3.5 h-3.5 ${syncingCalendar ? 'animate-spin' : ''}`} />
                <span className="hidden sm:inline">Push Cal</span>
              </button>

              <button
                type="button"
                onClick={handleCalendarPull}
                disabled={syncingCalendar || pullingCalendar || loading}
                className="flex items-center space-x-1 p-1.5 sm:px-2.5 sm:py-1.5 rounded-lg bg-sky-950/60 hover:bg-sky-900/60 text-cyan-300 border border-sky-800/40 text-xs font-mono transition disabled:opacity-50"
                title="Pull applied jobs from Google Calendar event and merge into UI"
              >
                <Download className={`w-3.5 h-3.5 ${pullingCalendar ? 'animate-spin' : ''}`} />
                <span className="hidden sm:inline">Pull Cal</span>
              </button>

              <button
                type="button"
                onClick={handleOpenJsonModal}
                className="flex items-center space-x-1 p-1.5 sm:px-2.5 sm:py-1.5 rounded-lg bg-indigo-950/60 hover:bg-indigo-900/60 text-indigo-300 border border-indigo-800/40 text-xs font-mono transition"
                title="View, copy, or paste applied_jobs.json"
              >
                <Code2 className="w-3.5 h-3.5" />
                <span className="hidden sm:inline">JSON Sync</span>
              </button>

              <button
                type="button"
                onClick={loadHistory}
                disabled={loading}
                className="p-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 text-slate-400 hover:text-cyan-300 border border-slate-800 transition disabled:opacity-50"
                title="Refresh History"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${loading ? 'animate-spin text-cyan-400' : ''}`} />
              </button>
            </div>
          </div>

          {/* Bottom Row: Tab Selector (Full width, responsive) */}
          <div className="flex items-center p-0.5 rounded-xl bg-slate-950/80 border border-sky-900/40 font-mono text-[11px] w-full">
            <button
              type="button"
              onClick={() => setActiveTab('applied')}
              className={`flex-1 flex items-center justify-center space-x-1 px-2.5 py-1.5 rounded-lg transition whitespace-nowrap ${
                activeTab === 'applied'
                  ? 'bg-cyan-950/70 text-cyan-300 font-bold border border-cyan-500/40 shadow-sm'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              <CheckCircle2 className="w-3 h-3 text-emerald-400 shrink-0" />
              <span>Recently Applied</span>
              <span className="ml-1 px-1.5 py-0.2 rounded-full text-[10px] bg-emerald-950/60 text-emerald-300 border border-emerald-500/30">
                {appliedJobs.length}
              </span>
            </button>

            <button
              type="button"
              onClick={() => setActiveTab('skipped')}
              className={`flex-1 flex items-center justify-center space-x-1 px-2.5 py-1.5 rounded-lg transition whitespace-nowrap ${
                activeTab === 'skipped'
                  ? 'bg-amber-950/70 text-amber-300 font-bold border border-amber-500/40 shadow-sm'
                  : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              <SkipForward className="w-3 h-3 text-amber-400 shrink-0" />
              <span>Skipped Jobs</span>
              <span className="ml-1 px-1.5 py-0.2 rounded-full text-[10px] bg-amber-950/60 text-amber-300 border border-amber-500/30">
                {skippedJobs.length}
              </span>
            </button>
          </div>
        </div>

        {/* Feedback Alert */}
        {feedback && (
          <div className="p-2.5 rounded-xl bg-cyan-950/60 border border-cyan-500/40 text-center font-mono text-xs text-cyan-300 animate-fade-in flex items-center justify-center space-x-2">
            <Sparkles className="w-3.5 h-3.5 text-cyan-400" />
            <span>{feedback}</span>
          </div>
        )}

        {/* Search / Filter Filter Input */}
        {(appliedJobs.length > 0 || skippedJobs.length > 0) && (
          <div className="relative">
            <Search className="w-3.5 h-3.5 text-slate-500 absolute left-3 top-1/2 -translate-y-1/2" />
            <input
              type="text"
              value={filterQuery}
              onChange={(e) => setFilterQuery(e.target.value)}
              placeholder={`Filter ${activeTab === 'applied' ? 'applied' : 'skipped'} jobs by company or title...`}
              className="w-full pl-8 pr-3 py-1.5 bg-slate-950/60 border border-sky-900/30 rounded-xl text-xs font-mono text-slate-200 placeholder-slate-600 focus:outline-none focus:border-cyan-500/60 transition"
            />
            {filterQuery && (
              <button
                type="button"
                onClick={() => setFilterQuery('')}
                className="absolute right-2.5 top-1/2 -translate-y-1/2 text-slate-500 hover:text-slate-300"
              >
                <X className="w-3 h-3" />
              </button>
            )}
          </div>
        )}

        {/* Jobs List Container */}
        <div className="space-y-2 max-h-[460px] overflow-y-auto pr-1">
          {filteredList.length === 0 ? (
            <div className="py-8 text-center space-y-2">
              <div className="w-9 h-9 rounded-full bg-slate-950/60 border border-sky-900/30 flex items-center justify-center mx-auto text-slate-500">
                <Inbox className="w-4 h-4" />
              </div>
              <p className="text-xs font-mono text-slate-400">
                {filterQuery
                  ? `No matching positions found for "${filterQuery}".`
                  : activeTab === 'applied'
                  ? 'No applied positions recorded yet.'
                  : 'No skipped positions in queue.'}
              </p>
              <p className="text-[11px] text-slate-500">
                {activeTab === 'applied'
                  ? 'Approved job applications from the dashboard will be tracked here.'
                  : 'Positions skipped for later can be removed here to unlock them for reapplication.'}
              </p>
            </div>
          ) : (
            filteredList.map((job) => {
              const isWorking = actionLoadingKey === job.job_key;
              const isExpanded = activeTab === 'applied' && expandedJobKey === job.job_key;
              const isLoadingContacts = contactsLoadingKey === job.job_key;
              const cachedPayload = contactsCache[job.job_key];
              const contactsList = cachedPayload?.contacts ?? job.contacts ?? [];
              const emailsList = cachedPayload?.outreach_emails ?? job.outreach_emails ?? [];
              const outreachCachedAt = cachedPayload?.outreach_cached_at ?? job.outreach_cached_at;
              const contactErr = contactsError[job.job_key];

              return (
                <div
                  key={job.job_key}
                  onClick={() => handleToggleExpandJob(job)}
                  className={`p-3 rounded-xl bg-slate-950/50 border transition group ${
                    activeTab === 'applied'
                      ? 'cursor-pointer hover:border-cyan-500/40 ' +
                        (isExpanded ? 'border-cyan-500/50 bg-slate-950/80' : 'border-sky-950/80')
                      : 'border-sky-950/80 hover:border-sky-800/50'
                  }`}
                >
                  <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                    {/* Left: Job Meta */}
                    <div className="space-y-1 min-w-0 flex-1">
                      <div className="flex items-center space-x-2">
                        {activeTab === 'applied' ? (
                          <CheckCircle2 className="w-3.5 h-3.5 text-emerald-400 flex-shrink-0" />
                        ) : (
                          <SkipForward className="w-3.5 h-3.5 text-amber-400 flex-shrink-0" />
                        )}
                        <span className="font-bold text-white text-xs md:text-sm truncate">
                          {job.company}
                        </span>
                        {job.timestamp > 0 && (
                          <span className="text-[10px] font-mono px-1.5 py-0.2 rounded bg-slate-900 text-slate-400 border border-slate-800">
                            {formatJobTime(job.timestamp)}
                          </span>
                        )}
                        {activeTab === 'applied' && (
                          <span className="inline-flex items-center space-x-1 text-[10px] font-mono px-1.5 py-0.2 rounded bg-cyan-950/50 text-cyan-300/90 border border-cyan-800/40">
                            <Users className="w-2.5 h-2.5" />
                            <span>
                              {outreachCachedAt != null ? `${contactsList.length} People` : 'Find People'}
                            </span>
                            {isExpanded ? (
                              <ChevronUp className="w-2.5 h-2.5" />
                            ) : (
                              <ChevronDown className="w-2.5 h-2.5" />
                            )}
                          </span>
                        )}
                      </div>

                      <div className="flex items-center space-x-2 text-xs font-mono text-slate-300">
                        <span className="truncate">{job.title}</span>
                        {job.location && (
                          <span className="text-[10px] text-slate-400 truncate hidden sm:inline">
                            · {job.location}
                          </span>
                        )}
                        {job.apply_url && job.apply_url !== 'N/A' && (
                          <a
                            href={job.apply_url}
                            target="_blank"
                            rel="noreferrer"
                            onClick={(e) => e.stopPropagation()}
                            className="text-cyan-400 hover:text-cyan-300 inline-flex items-center space-x-0.5 flex-shrink-0"
                            title="Open Application Posting"
                          >
                            <ExternalLink className="w-3 h-3" />
                          </a>
                        )}
                      </div>

                      {/* PDF Preview Pills (For Applied Jobs) */}
                      {activeTab === 'applied' && (job.resume_pdf || job.cover_letter_pdf || job.combined_pdf) && (
                        <div className="flex items-center space-x-1.5 pt-1" onClick={(e) => e.stopPropagation()}>
                          {job.resume_pdf && (
                            <button
                              type="button"
                              onClick={() => openPreview(job.resume_pdf!, job.company, 'Resume')}
                              className="px-2 py-0.5 rounded-md bg-slate-900/90 hover:bg-sky-950 border border-sky-900/40 hover:border-cyan-500/40 text-[10px] font-mono text-cyan-300 flex items-center space-x-1 transition"
                              title="Preview Resume"
                            >
                              <FileText className="w-2.5 h-2.5 text-cyan-400" />
                              <span>Resume</span>
                            </button>
                          )}
                          {job.cover_letter_pdf && (
                            <button
                              type="button"
                              onClick={() => openPreview(job.cover_letter_pdf!, job.company, 'Cover_Letter')}
                              className="px-2 py-0.5 rounded-md bg-slate-900/90 hover:bg-sky-950 border border-sky-900/40 hover:border-cyan-500/40 text-[10px] font-mono text-cyan-300 flex items-center space-x-1 transition"
                              title="Preview Cover Letter"
                            >
                              <Mail className="w-2.5 h-2.5 text-cyan-400" />
                              <span>Cover Letter</span>
                            </button>
                          )}
                          {job.combined_pdf && (
                            <button
                              type="button"
                              onClick={() => openPreview(job.combined_pdf!, job.company, 'Combined')}
                              className="px-2 py-0.5 rounded-md bg-cyan-950/40 hover:bg-cyan-900/40 border border-cyan-500/30 text-[10px] font-mono text-cyan-300 flex items-center space-x-1 transition"
                              title="Preview Combined"
                            >
                              <Files className="w-2.5 h-2.5 text-cyan-300" />
                              <span>Combined</span>
                            </button>
                          )}
                          {job.resume_pdf && job.simplify_upload?.ok && (
                            <span
                              className="px-2 py-0.5 rounded-md bg-emerald-950/50 border border-emerald-500/30 text-[10px] font-mono text-emerald-300 flex items-center space-x-1"
                              title={`Synced ${job.simplify_upload.uploaded_filename || 'resume'} to Simplify`}
                            >
                              <Check className="w-2.5 h-2.5 text-emerald-400" />
                              <span>Simplify</span>
                            </span>
                          )}
                          {job.resume_pdf && (!job.simplify_upload || !job.simplify_upload.ok) && job.resume_exists !== false && (
                            <button
                              type="button"
                              onClick={() => handleRetrySimplify(job)}
                              disabled={retryingSimplifyKey === job.job_key}
                              className="px-2 py-0.5 rounded-md bg-slate-900/90 hover:bg-amber-950/60 border border-amber-500/30 hover:border-amber-400/50 text-[10px] font-mono text-amber-300 flex items-center space-x-1 transition disabled:opacity-50"
                              title={
                                job.simplify_upload?.message ||
                                'Upload this tailored resume to Simplify'
                              }
                            >
                              {retryingSimplifyKey === job.job_key ? (
                                <Loader2 className="w-2.5 h-2.5 animate-spin text-amber-300" />
                              ) : (
                                <Upload className="w-2.5 h-2.5 text-amber-400" />
                              )}
                              <span>
                                {retryingSimplifyKey === job.job_key
                                  ? 'Uploading...'
                                  : job.simplify_upload
                                  ? 'Retry Simplify'
                                  : 'Sync Simplify'}
                              </span>
                            </button>
                          )}
                          {job.resume_pdf && (!job.simplify_upload || !job.simplify_upload.ok) && job.resume_exists === false && (
                            <span
                              className="px-2 py-0.5 rounded-md bg-slate-900/70 border border-slate-800 text-[10px] font-mono text-slate-500 flex items-center space-x-1"
                              title={`PDF not present on this host (${job.resume_pdf})`}
                            >
                              <Upload className="w-2.5 h-2.5 text-slate-600" />
                              <span>No Local PDF</span>
                            </span>
                          )}
                        </div>
                      )}
                    </div>

                    {/* Right Actions */}
                    <div className="flex items-center space-x-2 flex-shrink-0" onClick={(e) => e.stopPropagation()}>
                      {/* Reapply Action (Always available on skipped jobs, or applied jobs if desired) */}
                      {activeTab === 'skipped' && (
                        <button
                          type="button"
                          onClick={() => handleReapply(job)}
                          disabled={isWorking}
                          className="flex items-center space-x-1 px-3 py-1.5 rounded-lg bg-emerald-600/90 hover:bg-emerald-500 active:scale-95 text-white font-mono font-bold text-xs transition shadow-md shadow-emerald-950/50 disabled:opacity-50"
                          title="Reapply: Unlocks position & launches tailoring pipeline"
                        >
                          <RotateCcw className={`w-3 h-3 ${isWorking ? 'animate-spin' : ''}`} />
                          <span>REAPPLY</span>
                        </button>
                      )}

                      {/* Remove Action */}
                      <button
                        type="button"
                        onClick={() => handleRemove(job)}
                        disabled={isWorking}
                        className="p-1.5 rounded-lg bg-slate-900 hover:bg-rose-950/50 hover:text-rose-300 active:scale-95 text-slate-500 border border-slate-800 hover:border-rose-800/40 font-mono text-xs transition disabled:opacity-50"
                        title={
                          activeTab === 'skipped'
                            ? 'Remove from skipped list (unlocks for reapplication)'
                            : 'Remove from applied list (allows re-applying)'
                        }
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>

                  {/* Expanded People & Emails Outreach Drawer */}
                  {isExpanded && (
                    <div
                      onClick={(e) => e.stopPropagation()}
                      className="mt-3 pt-3 border-t border-sky-900/40 space-y-2.5 animate-fade-in"
                    >
                      <div className="flex items-center justify-between">
                        <div className="flex items-center space-x-2 text-[11px] font-mono text-cyan-300">
                          <Users className="w-3.5 h-3.5 text-cyan-400" />
                          <span className="font-semibold">
                            People at {job.company} ({contactsList.length})
                          </span>
                          {outreachCachedAt != null && (
                            <span className="text-[10px] text-slate-500">
                              · {formatJobTime(outreachCachedAt)}
                            </span>
                          )}
                        </div>
                        <button
                          type="button"
                          onClick={() => loadContactsForJob(job, true)}
                          disabled={isLoadingContacts}
                          className="flex items-center space-x-1 px-2 py-1 rounded-md bg-slate-900 hover:bg-slate-800 border border-slate-800 text-[10px] font-mono text-slate-300 transition disabled:opacity-50"
                          title="Refresh contacts via agy"
                        >
                          <RefreshCw className={`w-2.5 h-2.5 ${isLoadingContacts ? 'animate-spin' : ''}`} />
                          <span>Refresh</span>
                        </button>
                      </div>

                      {isLoadingContacts && (
                        <div className="p-3 rounded-lg bg-slate-900/70 border border-sky-900/30 flex items-center space-x-2.5 text-xs font-mono text-cyan-300">
                          <Loader2 className="w-4 h-4 animate-spin text-cyan-400 flex-shrink-0" />
                          <span>Finding recruiters, managers & engineers at {job.company}...</span>
                        </div>
                      )}

                      {!isLoadingContacts && contactErr && (
                        <div className="p-2.5 rounded-lg bg-rose-950/30 border border-rose-800/40 flex items-center justify-between text-xs font-mono text-rose-300">
                          <span className="truncate">{contactErr}</span>
                          <button
                            type="button"
                            onClick={() => loadContactsForJob(job, true)}
                            className="px-2 py-0.5 rounded bg-rose-900/50 hover:bg-rose-800/60 text-rose-100 text-[10px] ml-2 flex-shrink-0"
                          >
                            Retry
                          </button>
                        </div>
                      )}

                      {!isLoadingContacts && !contactErr && emailsList.length > 0 && (
                        <div className="flex flex-wrap items-center gap-1.5">
                          {emailsList.slice(0, 2).map((em) => {
                            const isPublic = em.confidence === 'publicly_listed';
                            const isCopied = copiedEmail === em.email;
                            return (
                              <button
                                key={em.email}
                                type="button"
                                onClick={() => handleCopyEmail(em.email)}
                                title={em.note || (isPublic ? 'Publicly listed email' : 'Pattern guess (MX valid)')}
                                className={`inline-flex items-center space-x-1.5 px-2 py-1 rounded-lg border text-[11px] font-mono transition ${
                                  isPublic
                                    ? 'bg-emerald-950/40 border-emerald-700/40 text-emerald-300 hover:border-emerald-500/60'
                                    : 'bg-amber-950/30 border-amber-700/40 text-amber-300 hover:border-amber-500/60'
                                }`}
                              >
                                <Mail className="w-3 h-3 flex-shrink-0" />
                                <span>{em.email}</span>
                                <span className="text-[9px] px-1 rounded bg-black/30 uppercase">
                                  {isPublic ? 'Public' : 'Guess'}
                                </span>
                                {isCopied ? (
                                  <Check className="w-3 h-3 text-emerald-400" />
                                ) : (
                                  <Copy className="w-3 h-3 opacity-70" />
                                )}
                              </button>
                            );
                          })}
                        </div>
                      )}

                      {!isLoadingContacts && !contactErr && contactsList.length === 0 && (
                        <p className="text-[11px] font-mono text-slate-500 py-1">
                          No public LinkedIn profiles indexed for {job.company} right now.
                        </p>
                      )}

                      {!isLoadingContacts && contactsList.length > 0 && (
                        <div className="grid grid-cols-1 md:grid-cols-2 gap-2">
                          {contactsList.map((c) => {
                            const catStyle =
                              c.category === 'recruiter'
                                ? 'bg-indigo-950/60 text-indigo-300 border-indigo-700/40'
                                : c.category === 'hiring_manager'
                                ? 'bg-purple-950/60 text-purple-300 border-purple-700/40'
                                : c.category === 'leadership'
                                ? 'bg-amber-950/60 text-amber-300 border-amber-700/40'
                                : 'bg-cyan-950/60 text-cyan-300 border-cyan-700/40';
                            const catLabel =
                              c.persona_label ||
                              (c.category === 'recruiter'
                                ? 'Recruiter (HR)'
                                : c.category === 'hiring_manager'
                                ? 'Hiring Manager'
                                : c.category === 'leadership'
                                ? 'Leadership'
                                : 'Team Engineer');
                            return (
                              <div
                                key={c.linkedin_url}
                                className={`p-2.5 rounded-lg bg-slate-900/70 flex items-start justify-between gap-2 ${
                                  c.best_target
                                    ? 'border border-emerald-500/50 ring-1 ring-emerald-500/20'
                                    : 'border border-slate-800/80'
                                }`}
                              >
                                <div className="min-w-0 space-y-0.5">
                                  <div className="flex items-center space-x-1.5 flex-wrap">
                                    <span className="text-xs font-bold text-white truncate">{c.name}</span>
                                    <span className={`text-[9px] font-mono px-1.5 py-0.2 rounded border ${catStyle}`}>
                                      {catLabel}
                                    </span>
                                    {c.best_target && (
                                      <span className="text-[9px] font-mono px-1.5 py-0.2 rounded border bg-emerald-950/70 text-emerald-300 border-emerald-700/50">
                                        Best first contact
                                      </span>
                                    )}
                                  </div>
                                  <p className="text-[11px] font-mono text-slate-300 truncate">{c.role_title}</p>
                                  {c.why ? (
                                    <p className="text-[10px] text-emerald-300/90 truncate">{c.why}</p>
                                  ) : (
                                    c.match_hook && (
                                      <p className="text-[10px] text-slate-500 truncate">{c.match_hook}</p>
                                    )
                                  )}
                                </div>
                                <a
                                  href={c.linkedin_url}
                                  target="_blank"
                                  rel="noreferrer"
                                  className="inline-flex items-center space-x-1 px-2 py-1 rounded-md bg-sky-950/70 hover:bg-sky-900 border border-sky-700/40 text-[10px] font-mono text-cyan-300 flex-shrink-0 transition"
                                  title="Open LinkedIn Profile"
                                >
                                  <span>LinkedIn</span>
                                  <ExternalLink className="w-2.5 h-2.5" />
                                </a>
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })
          )}
        </div>
      </section>

      {/* PDF Lightbox Modal (Portaled directly to document.body for standalone PWA & mobile containment fix) */}
      {previewPdfUrl &&
        typeof document !== 'undefined' &&
        createPortal(
          <div
            className="fixed inset-0 z-50 flex items-center justify-center p-2 sm:p-4 md:p-6 bg-black/80 backdrop-blur-md animate-fade-in pt-[env(safe-area-inset-top)] pb-[env(safe-area-inset-bottom)]"
            onClick={() => setPreviewPdfUrl(null)}
          >
            <div
              className="nexus-glass rounded-2xl w-full max-w-4xl h-[92vh] sm:h-[88vh] md:h-[85vh] flex flex-col overflow-hidden border border-cyan-500/40 shadow-2xl"
              onClick={(e) => e.stopPropagation()}
            >
              <div className="flex items-center justify-between px-3 sm:px-4 py-2.5 sm:py-3 border-b border-sky-900/40 bg-slate-950/60">
                <div className="flex items-center space-x-2 text-xs font-mono text-cyan-300 min-w-0">
                  <Eye className="w-4 h-4 shrink-0" />
                  <span className="truncate">ARCHIVED DOCUMENT PREVIEW</span>
                </div>
                <div className="flex items-center space-x-1.5 sm:space-x-2 shrink-0">
                  <button
                    type="button"
                    onClick={handleDownloadPdf}
                    disabled={downloadingPdf}
                    className="flex items-center space-x-1 sm:space-x-1.5 px-2.5 py-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 active:scale-95 text-slate-950 font-mono font-bold text-xs transition shadow-lg shadow-cyan-950/40 disabled:opacity-50"
                    title="Save PDF directly to device (triggers native Save to Files on mobile)"
                  >
                    {downloadingPdf ? (
                      <Loader2 className="w-3.5 h-3.5 animate-spin" />
                    ) : (
                      <Download className="w-3.5 h-3.5" />
                    )}
                    <span className="hidden xs:inline">Save PDF</span>
                  </button>
                  <a
                    href={previewPdfUrl}
                    target="_blank"
                    rel="noreferrer"
                    className="p-1.5 rounded-lg bg-sky-950/60 hover:bg-sky-900/60 text-cyan-400 border border-sky-700/40"
                    title="Open in Full Tab"
                  >
                    <Maximize2 className="w-3.5 h-3.5" />
                  </a>
                  <button
                    type="button"
                    onClick={() => setPreviewPdfUrl(null)}
                    className="p-1.5 rounded-lg bg-slate-900 hover:bg-rose-950/60 text-slate-400 hover:text-rose-300 border border-slate-800"
                    title="Close preview"
                  >
                    <X className="w-4 h-4" />
                  </button>
                </div>
              </div>
              <iframe
                key={previewPdfUrl}
                src={previewPdfUrl}
                className="w-full flex-1 bg-white border-0"
                title="Archived PDF Viewer"
              />
            </div>
          </div>,
          document.body
        )}

      {/* Copy / Paste JSON Sync Modal */}
      {showJsonModal && (
        <div
          className="fixed inset-0 z-50 flex items-center justify-center p-3 md:p-6 bg-black/80 backdrop-blur-md animate-fade-in"
          onClick={() => setShowJsonModal(false)}
        >
          <div
            className="nexus-glass rounded-2xl w-full max-w-2xl max-h-[85vh] flex flex-col overflow-hidden border border-cyan-500/40 shadow-2xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-center justify-between px-4 py-3 border-b border-sky-900/40 bg-slate-950/60">
              <div className="flex items-center space-x-2 text-xs font-mono text-cyan-300">
                <Code2 className="w-4 h-4" />
                <span>APPLIED_JOBS.JSON SYNC & COPY</span>
              </div>
              <button
                type="button"
                onClick={() => setShowJsonModal(false)}
                className="p-1.5 rounded-lg bg-slate-900 hover:bg-rose-950/60 text-slate-400 hover:text-rose-300 border border-slate-800"
              >
                <X className="w-4 h-4" />
              </button>
            </div>

            <div className="p-4 flex flex-col space-y-3 flex-1 overflow-hidden">
              <p className="text-xs text-slate-300 leading-relaxed">
                Copy this JSON array to paste into your server’s <code className="text-cyan-400 font-mono">applied_jobs.json</code>, or paste in keys from your server and click <strong className="text-emerald-400">Import & Sync UI</strong> to update Orion.
              </p>

              <textarea
                value={rawJsonText}
                onChange={(e) => setRawJsonText(e.target.value)}
                rows={12}
                className="w-full font-mono text-xs p-3 rounded-xl bg-slate-950 border border-sky-900/50 text-cyan-300 focus:outline-none focus:border-cyan-400/80 resize-none overflow-y-auto"
                placeholder='["stripe_software_engineer_intern", ...]'
              />

              <div className="flex items-center justify-between pt-2">
                <button
                  type="button"
                  onClick={handleCopyJson}
                  className="flex items-center space-x-1.5 px-3 py-1.5 rounded-lg bg-cyan-950/70 hover:bg-cyan-900/70 text-cyan-300 border border-cyan-500/40 text-xs font-mono transition"
                >
                  {copied ? <Check className="w-3.5 h-3.5 text-emerald-400" /> : <Copy className="w-3.5 h-3.5" />}
                  <span>{copied ? 'Copied to Clipboard!' : 'Copy JSON'}</span>
                </button>

                <div className="flex items-center space-x-2">
                  <button
                    type="button"
                    onClick={() => setShowJsonModal(false)}
                    className="px-3 py-1.5 rounded-lg bg-slate-900 text-slate-400 hover:text-slate-200 text-xs font-mono transition"
                  >
                    Cancel
                  </button>
                  <button
                    type="button"
                    onClick={handleImportJson}
                    disabled={importingJson || !rawJsonText.trim()}
                    className="flex items-center space-x-1.5 px-3.5 py-1.5 rounded-lg bg-emerald-600 hover:bg-emerald-500 text-white font-mono text-xs font-bold transition disabled:opacity-50"
                  >
                    <Upload className={`w-3.5 h-3.5 ${importingJson ? 'animate-spin' : ''}`} />
                    <span>Import & Sync UI</span>
                  </button>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
};
