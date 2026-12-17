import React, { useState, useEffect } from 'react';
import { createPortal } from 'react-dom';
import {
  Briefcase,
  ExternalLink,
  Check,
  CheckCircle2,
  X,
  FileText,
  Mail,
  Files,
  Eye,
  Maximize2,
  Download,
  Loader2,
  Sparkles,
  RotateCcw,
  UploadCloud,
  AlertTriangle,
  MapPin,
  BookmarkPlus,
  BookmarkCheck,
} from 'lucide-react';
import { JobPendingResponse, CandidateJob, SimplifyStatus } from '../types/orion';
import {
  resolveJob,
  saveJobCopy,
  submitJobLocation,
  selectCandidate,
  skipCandidate,
  applyCandidate,
  skipAllCandidates,
  getJobPdfUrl,
  downloadPdfFile,
  fetchSimplifyStatus,
  triggerSimplifyLogin,
} from '../api/client';

interface JobBridgeCardProps {
  pendingBridge: JobPendingResponse | null;
  isLoading: boolean;
  onRefresh: () => void;
}

export const JobBridgeCard: React.FC<JobBridgeCardProps> = ({
  pendingBridge,
  isLoading,
  onRefresh,
}) => {
  const [resolving, setResolving] = useState(false);
  const [resolvingApprove, setResolvingApprove] = useState(false);
  const [savingCopy, setSavingCopy] = useState(false);
  const [feedback, setFeedback] = useState<string | null>(null);
  const [feedbackTone, setFeedbackTone] = useState<'info' | 'warning'>('info');
  const [simplifyStatus, setSimplifyStatus] = useState<SimplifyStatus | null>(null);
  const [simplifyNeedsLogin, setSimplifyNeedsLogin] = useState(false);
  const [startingLogin, setStartingLogin] = useState(false);
  const [previewPdfUrl, setPreviewPdfUrl] = useState<string | null>(null);
  const [previewPdfFilename, setPreviewPdfFilename] = useState<string>('document.pdf');
  const [downloadingPdf, setDownloadingPdf] = useState(false);
  const [selectingKey, setSelectingKey] = useState<string | null>(null);
  const [skippingKeys, setSkippingKeys] = useState<Set<string>>(new Set());
  const [skippingAll, setSkippingAll] = useState(false);
  const [locationInput, setLocationInput] = useState('');
  const [descriptionInput, setDescriptionInput] = useState('');
  const [submittingLocation, setSubmittingLocation] = useState(false);

  const loadSimplifyStatus = async () => {
    try {
      const s = await fetchSimplifyStatus();
      setSimplifyStatus(s);
      if (s.configured) {
        setSimplifyNeedsLogin(false);
      }
    } catch {
      // Ignore status fetch error if unauthed
    }
  };

  useEffect(() => {
    loadSimplifyStatus();
  }, []);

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

  // Automatically reset local selecting state once Stage 2 Review arrives or queue empties
  useEffect(() => {
    if (pendingBridge?.stage === 'review') {
      setSelectingKey(null);
      setFeedback(null);
      setFeedbackTone('info');
    } else if (!pendingBridge?.pending) {
      setSelectingKey(null);
    }
  }, [pendingBridge?.stage, pendingBridge?.pending]);

  useEffect(() => {
    if (pendingBridge?.stage !== 'need_location') {
      setLocationInput('');
      setDescriptionInput('');
      setSubmittingLocation(false);
    }
  }, [pendingBridge?.stage, pendingBridge?.job?.job_key]);

  const activeTailoringKey =
    selectingKey ||
    (pendingBridge?.status === 'selected' ? pendingBridge?.selected_key : null) ||
    (pendingBridge?.tailoring_status?.running ? pendingBridge?.selected_key : null);
  const isAnyTailoring = Boolean(activeTailoringKey);

  const handleConnectSimplify = async () => {
    setStartingLogin(true);
    try {
      const res = await triggerSimplifyLogin();
      setFeedbackTone('info');
      setFeedback(res.message || 'Opened Simplify login window on desktop.');
      setTimeout(() => {
        loadSimplifyStatus();
      }, 4000);
    } catch (err: unknown) {
      setFeedbackTone('warning');
      setFeedback(err instanceof Error ? err.message : 'Failed to start Simplify login');
    } finally {
      setStartingLogin(false);
    }
  };

  const handleResolve = async (approved: boolean) => {
    setResolving(true);
    setResolvingApprove(approved);
    setFeedback(null);
    setFeedbackTone('info');
    try {
      const res = await resolveJob(approved);
      const uploadRes = res.simplify_upload;
      const uploadFailed = Boolean(approved && uploadRes && !uploadRes.ok && uploadRes.status !== 'disabled');
      if (uploadRes?.needs_login || uploadRes?.status === 'auth_required') {
        setSimplifyNeedsLogin(true);
      }
      setFeedbackTone(uploadFailed ? 'warning' : 'info');
      setFeedback(res.message || (approved ? 'Application Approved!' : 'Job Skipped.'));
      loadSimplifyStatus();
      setTimeout(
        () => {
          onRefresh();
        },
        400
      );
      setTimeout(
        () => {
          setFeedback(null);
          setFeedbackTone('info');
        },
        uploadFailed ? 6000 : 2500
      );
    } catch (err: unknown) {
      setFeedbackTone('warning');
      setFeedback(err instanceof Error ? err.message : 'Action failed');
    } finally {
      setResolving(false);
      setResolvingApprove(false);
    }
  };

  const handleSaveCopy = async () => {
    if (savingCopy) return;
    setSavingCopy(true);
    setFeedback(null);
    setFeedbackTone('info');
    try {
      const res = await saveJobCopy();
      setFeedbackTone('info');
      setFeedback(res.message || 'Saved copy to output/saved/.');
      onRefresh();
      setTimeout(() => {
        setFeedback(null);
        setFeedbackTone('info');
      }, 3000);
    } catch (err: unknown) {
      setFeedbackTone('warning');
      setFeedback(err instanceof Error ? err.message : 'Failed to save copy');
    } finally {
      setSavingCopy(false);
    }
  };

  const handleSelectCandidate = async (jobKey: string) => {
    setSelectingKey(jobKey);
    const activeModel = pendingBridge?.tailoring_status?.model || 'Gemini 3.8 Flash High';
    setFeedback(`Scraping posting and tailoring application documents with ${activeModel}...`);
    try {
      await selectCandidate(jobKey);
      onRefresh();
    } catch (err: unknown) {
      setFeedback(err instanceof Error ? err.message : 'Selection failed');
      setSelectingKey(null);
    }
  };

  const handleSkipCandidate = async (jobKey: string) => {
    setSkippingKeys((prev) => new Set(prev).add(jobKey));
    try {
      await skipCandidate(jobKey);
      onRefresh();
    } catch (err: unknown) {
      console.error('Skip candidate error:', err);
    }
  };

  const handleApplyCandidate = async (candidate: CandidateJob) => {
    if (candidate.url) {
      window.open(candidate.url, '_blank', 'noopener,noreferrer');
    }
    setSkippingKeys((prev) => new Set(prev).add(candidate.job_key));
    try {
      await applyCandidate(candidate.job_key);
      setFeedback(`Marked ${candidate.company} as Applied!`);
      setTimeout(() => setFeedback(null), 1500);
      onRefresh();
    } catch (err: unknown) {
      setSkippingKeys((prev) => {
        const next = new Set(prev);
        next.delete(candidate.job_key);
        return next;
      });
      setFeedback(err instanceof Error ? err.message : 'Apply failed');
    }
  };

  const handleSkipAll = async () => {
    if (!window.confirm('Skip all remaining candidate listings in this batch?')) return;
    setSkippingAll(true);
    try {
      await skipAllCandidates();
      setSkippingKeys(new Set());
      onRefresh();
    } catch (err: unknown) {
      console.error('Skip all error:', err);
    } finally {
      setSkippingAll(false);
    }
  };

  const pendingJob = pendingBridge?.job;
  const isScreenBatch = pendingBridge?.stage === 'screen_batch';
  const isNeedLocation = pendingBridge?.stage === 'need_location';
  const allCandidates: CandidateJob[] = pendingBridge?.candidates || [];
  const activeCandidates = allCandidates.filter((c) => !skippingKeys.has(c.job_key));

  const handleSubmitLocation = async (skipped: boolean) => {
    if (!skipped && !locationInput.trim()) {
      setFeedbackTone('warning');
      setFeedback('Enter a job location (e.g., Markham, ON) or click Omit Location.');
      return;
    }
    setSubmittingLocation(true);
    setFeedback(null);
    setFeedbackTone('info');
    try {
      await submitJobLocation({
        location: skipped ? '' : locationInput.trim(),
        description: descriptionInput.trim() || undefined,
        skipped,
      });
      setFeedbackTone('info');
      setFeedback('Location submitted — tailoring application...');
      onRefresh();
    } catch (err: unknown) {
      setFeedbackTone('warning');
      setFeedback(err instanceof Error ? err.message : 'Failed to submit location');
    } finally {
      setSubmittingLocation(false);
    }
  };

  const openPreview = (pdfFile: string, docLabel: string = 'Document') => {
    const url = getJobPdfUrl(pdfFile);
    const companyClean = (pendingJob?.company || 'Job').replace(/[^a-zA-Z0-9_-]/g, '_');
    const fileClean = pdfFile.split('/').pop() || `${docLabel}.pdf`;
    const hasCompanyPrefix = fileClean.toLowerCase().startsWith(`${companyClean.toLowerCase()}_`);
    setPreviewPdfFilename(hasCompanyPrefix ? fileClean : `${companyClean}_${fileClean}`);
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

  const isPending = Boolean(pendingBridge && pendingBridge.pending);

  return (
    <>
      <section className="nexus-glass rounded-2xl p-4 md:p-5 flex flex-col space-y-4">
        {/* Header */}
        <div className="flex items-center justify-between pb-3 border-b border-sky-900/30">
          <div className="flex items-center space-x-2">
            <Briefcase className="w-4 h-4 text-cyan-400" />
            <h2 className="text-xs md:text-sm font-bold font-mono tracking-wider text-slate-200 uppercase">
              Job Application Bridge
            </h2>
          </div>
          <div className="flex items-center space-x-2">
            {simplifyStatus && !simplifyStatus.configured && (
              <button
                type="button"
                onClick={handleConnectSimplify}
                disabled={startingLogin}
                className="flex items-center space-x-1 px-2 py-0.5 rounded-full bg-amber-950/50 hover:bg-amber-900/50 text-amber-300 border border-amber-500/40 text-[10px] font-mono transition disabled:opacity-50"
                title="Sign in once to enable automatic Simplify resume uploads"
              >
                <UploadCloud className="w-3 h-3" />
                <span>{startingLogin ? 'Opening...' : 'Connect Simplify'}</span>
              </button>
            )}
            <span
              className={`text-[10px] font-mono px-2.5 py-0.5 rounded-full border ${
                isLoading
                  ? 'bg-slate-900 text-slate-500 border-slate-800'
                  : isAnyTailoring
                  ? 'bg-cyan-950/60 text-cyan-300 border-cyan-500/50 animate-pulse font-semibold'
                  : isScreenBatch
                  ? 'bg-cyan-950/50 text-cyan-300 border-cyan-500/40 font-semibold'
                  : isNeedLocation
                  ? 'bg-amber-950/50 text-amber-300 border-amber-500/50 animate-pulse font-semibold'
                  : pendingBridge?.stage === 'tailoring'
                  ? 'bg-cyan-950/60 text-cyan-300 border-cyan-500/50 animate-pulse font-semibold'
                  : pendingJob
                  ? 'bg-amber-950/40 text-amber-300 border-amber-500/40 animate-pulse font-semibold'
                  : 'bg-slate-900 text-slate-500 border-slate-800'
              }`}
            >
              {isLoading
                ? 'POLLING...'
                : isAnyTailoring
                ? `● ${(pendingBridge?.tailoring_status?.model || 'GEMINI 3.8 FLASH HIGH').toUpperCase()} TAILORING`
                : isScreenBatch
                ? `● ${activeCandidates.length} CANDIDATES READY`
                : isNeedLocation
                ? '● LOCATION REQUIRED'
                : pendingBridge?.stage === 'tailoring'
                ? '● TAILORING IN PROGRESS'
                : pendingJob
                ? 'ACTION REQUIRED'
                : 'IDLE'}
            </span>
          </div>
        </div>

        {/* Feedback / Notification Banner */}
        {feedback && (
          <div
            className={`p-2.5 rounded-xl border font-mono text-xs animate-fade-in flex flex-wrap items-center justify-center gap-2 ${
              feedbackTone === 'warning'
                ? 'bg-amber-950/60 border-amber-500/40 text-amber-200'
                : 'bg-sky-950/60 border-cyan-500/30 text-cyan-300'
            }`}
          >
            {feedbackTone === 'warning' ? (
              <AlertTriangle className="w-3.5 h-3.5 text-amber-400 shrink-0" />
            ) : (
              <Loader2 className="w-3.5 h-3.5 animate-spin text-cyan-400 shrink-0" />
            )}
            <span className="text-center">{feedback}</span>
            {simplifyNeedsLogin && (
              <button
                type="button"
                onClick={handleConnectSimplify}
                disabled={startingLogin}
                className="px-2 py-0.5 rounded-md bg-amber-600 hover:bg-amber-500 text-slate-950 font-bold text-[10px] transition disabled:opacity-50"
              >
                {startingLogin ? 'Opening...' : 'Connect Simplify'}
              </button>
            )}
          </div>
        )}

        {/* Empty State */}
        {!isPending && (
          <div className="py-7 text-center space-y-2">
            <div className="w-10 h-10 rounded-full bg-sky-950/40 border border-sky-800/30 flex items-center justify-center mx-auto text-sky-400/60">
              <Briefcase className="w-5 h-5" />
            </div>
            <p className="text-xs font-mono text-slate-400">No pending job applications waiting for approval.</p>
            <p className="text-[11px] text-slate-500">
              Applications queued by the headless scraper or CLI will appear here for 1-click review.
            </p>
          </div>
        )}

        {/* STAGE 1: Multi-Candidate Batch Screening State */}
        {isPending && isScreenBatch && (
          <div className="space-y-3 pt-1">
            <div className="flex items-center justify-between bg-slate-950/60 border border-sky-900/30 rounded-xl px-3 py-2 text-xs">
              <div className="flex items-center space-x-2">
                <span className="text-cyan-400 font-mono font-bold">
                  {activeCandidates.length} Listing{activeCandidates.length === 1 ? '' : 's'}
                </span>
                <span className="text-slate-400 text-[11px]">Ready to screen</span>
              </div>
              <button
                type="button"
                onClick={handleSkipAll}
                disabled={skippingAll || isAnyTailoring}
                className="flex items-center space-x-1 px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 text-slate-400 hover:text-slate-200 text-[11px] font-mono border border-slate-800 transition disabled:opacity-50"
              >
                <RotateCcw className="w-3 h-3 text-slate-400" />
                <span>Skip All & Next</span>
              </button>
            </div>

            {/* Dynamic AI Tailoring Progress Banner */}
            {isAnyTailoring && (
              <div className="bg-cyan-950/40 border border-cyan-500/40 rounded-xl p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 animate-pulse">
                <div className="flex items-center space-x-2.5 min-w-0">
                  <Loader2 className="w-4 h-4 text-cyan-400 animate-spin shrink-0" />
                  <div className="min-w-0">
                    <div className="flex items-center space-x-2">
                      <span className="text-xs font-mono font-bold text-cyan-300">
                        {pendingBridge?.tailoring_status?.model || 'Gemini 3.8 Flash High'} Active
                      </span>
                      <span className="text-[10px] px-1.5 py-0.5 rounded bg-cyan-500/20 text-cyan-300 border border-cyan-500/30 font-mono">
                        Tailoring Documents
                      </span>
                    </div>
                    <p className="text-xs text-slate-300 truncate mt-0.5">
                      {pendingBridge?.tailoring_status?.status_text ||
                        'Synthesizing LaTeX CV and Cover Letter in parallel...'}
                    </p>
                  </div>
                </div>
                <span className="text-[11px] font-mono text-cyan-400/80 shrink-0">
                  Model Latency Buffer Active
                </span>
              </div>
            )}

            {/* Candidates Scroll List */}
            <div className="space-y-2 max-h-[480px] overflow-y-auto pr-1">
              {activeCandidates.map((c, i) => {
                const ageDays = typeof c.age_days === 'number' ? c.age_days : 999;
                let badgeColor = 'bg-slate-900 text-slate-400 border-slate-800';
                if (ageDays <= 3) {
                  badgeColor = 'bg-emerald-500/20 text-emerald-400 border-emerald-500/40';
                } else if (ageDays <= 10) {
                  badgeColor = 'bg-amber-500/20 text-amber-400 border-amber-500/40';
                }

                const isThisTailoring = activeTailoringKey === c.job_key;

                return (
                  <div
                    key={c.job_key || i}
                    className={`p-3 rounded-xl border transition flex flex-col sm:flex-row sm:items-center justify-between gap-3 shadow-sm ${
                      isThisTailoring
                        ? 'bg-cyan-950/40 border-cyan-500/50 ring-1 ring-cyan-500/40 shadow-lg shadow-cyan-950/30'
                        : 'bg-slate-950/70 hover:bg-slate-950 border-sky-900/30 hover:border-cyan-500/40'
                    }`}
                  >
                    <div className="flex items-start sm:items-center space-x-3 min-w-0">
                      <span className="w-6 h-6 rounded-md bg-slate-900 border border-slate-800 text-cyan-300 font-mono text-xs flex items-center justify-center font-bold shrink-0">
                        #{c.index || i + 1}
                      </span>
                      <div className="min-w-0 space-y-0.5">
                        <div className="flex items-center space-x-2 flex-wrap">
                          <span className="font-bold text-sm text-white truncate max-w-[280px]">
                            {c.title || 'Unknown Role'}
                          </span>
                          <span
                            className={`px-2 py-0.5 rounded-full text-[10px] font-semibold border whitespace-nowrap ${badgeColor}`}
                          >
                            {c.age_label || 'Recent'}
                          </span>
                          {c.date_display && (
                            <span className="text-[10px] text-slate-500 hidden md:inline font-mono">
                              ({c.date_display})
                            </span>
                          )}
                        </div>
                        <div className="text-xs text-slate-400 flex items-center space-x-1.5 flex-wrap">
                          <span className="text-cyan-300 font-medium">{c.company}</span>
                          <span className="text-slate-600">·</span>
                          <span className="text-slate-400 truncate max-w-[200px]">
                            {c.location || 'Remote'}
                          </span>
                          {c.terms && c.terms.length > 0 && (
                            <>
                              <span className="text-slate-600">·</span>
                              <span className="text-slate-500 text-[10px]">{c.terms.join(', ')}</span>
                            </>
                          )}
                        </div>
                      </div>
                    </div>

                    <div className="flex items-center space-x-1.5 shrink-0 self-end sm:self-center">
                      {c.url && (
                        <a
                          href={c.url}
                          target="_blank"
                          rel="noreferrer"
                          className="flex items-center space-x-1 px-2.5 py-1.5 rounded-lg bg-slate-900 hover:bg-slate-800 text-slate-300 hover:text-white border border-slate-800 hover:border-slate-700 text-xs font-mono transition"
                          title="Open Job Posting in new tab"
                        >
                          <span>View</span>
                          <ExternalLink className="w-3 h-3 text-cyan-400" />
                        </a>
                      )}
                      <button
                        type="button"
                        onClick={() => handleApplyCandidate(c)}
                        disabled={isAnyTailoring}
                        className="flex items-center space-x-1 px-2.5 py-1.5 rounded-lg bg-sky-600/80 hover:bg-sky-500 active:scale-95 text-white font-mono font-bold text-xs transition shadow-sm disabled:opacity-40 disabled:cursor-not-allowed"
                        title="Open posting and mark as Applied without tailoring"
                      >
                        <CheckCircle2 className="w-3 h-3" />
                        <span>Apply</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => handleSelectCandidate(c.job_key)}
                        disabled={isAnyTailoring}
                        className={`flex items-center space-x-1 px-3 py-1.5 rounded-lg font-mono font-bold text-xs transition shadow-sm ${
                          isThisTailoring
                            ? 'bg-cyan-600/90 text-cyan-100 cursor-wait ring-2 ring-cyan-400/50'
                            : 'bg-emerald-600 hover:bg-emerald-500 active:scale-95 text-white disabled:opacity-40 disabled:cursor-not-allowed'
                        }`}
                      >
                        {isThisTailoring ? (
                          <>
                            <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            <span>Tailoring (Thinking)...</span>
                          </>
                        ) : (
                          <>
                            <Sparkles className="w-3 h-3" />
                            <span>Tailor</span>
                          </>
                        )}
                      </button>
                      <button
                        type="button"
                        onClick={() => handleSkipCandidate(c.job_key)}
                        disabled={isAnyTailoring}
                        className="p-1.5 rounded-lg bg-slate-900 hover:bg-rose-950/50 text-slate-400 hover:text-rose-300 border border-slate-800 hover:border-rose-900/50 transition disabled:opacity-40 disabled:cursor-not-allowed"
                        title="Skip this listing"
                      >
                        <X className="w-3.5 h-3.5" />
                      </button>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}

        {/* STAGE: Dedicated Dynamic Tailoring View */}
        {isPending && pendingBridge?.stage === 'tailoring' && (
          <div className="space-y-4 pt-1">
            <div className="bg-cyan-950/25 border border-cyan-500/40 rounded-xl p-4 space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-mono uppercase tracking-wider text-cyan-300 font-bold px-2 py-0.5 bg-cyan-500/15 rounded flex items-center space-x-1.5">
                  <span className="w-2 h-2 rounded-full bg-cyan-400 animate-ping inline-block" />
                  <span>{pendingBridge?.tailoring_status?.model || 'Gemini 3.8 Flash High'} Active</span>
                </span>
                <span className="text-xs font-mono text-cyan-400/80">AI Job Pipeline</span>
              </div>
              <div>
                <h3 className="text-base md:text-lg font-bold text-white tracking-tight">
                  {pendingBridge.job?.company || pendingBridge.tailoring_status?.current_job || 'Target Position'}
                </h3>
                <p className="text-xs font-medium text-slate-300 mt-0.5">
                  {pendingBridge.job?.title || 'Drafting tailored CV and Cover Letter...'}
                </p>
              </div>
              <div className="p-3 bg-slate-950/80 border border-cyan-500/30 rounded-lg flex items-center space-x-3">
                <Loader2 className="w-5 h-5 text-cyan-400 animate-spin shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-xs font-mono text-cyan-200 truncate">
                    {pendingBridge.tailoring_status?.status_text ||
                      'Synthesizing LaTeX document templates and tailoring experience...'}
                  </p>
                  <p className="text-[10px] text-slate-400 mt-0.5">
                    Live dynamic state: Review documents will appear automatically once compiled.
                  </p>
                </div>
              </div>
            </div>
          </div>
        )}

        {/* STAGE: Interactive Location / Description Prompt */}
        {isPending && isNeedLocation && pendingJob && (
          <div className="space-y-4 pt-1">
            <div className="bg-amber-950/20 border border-amber-500/40 rounded-xl p-4 space-y-3">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-mono uppercase tracking-wider text-amber-300 font-bold px-2 py-0.5 bg-amber-500/15 rounded flex items-center space-x-1.5">
                  <MapPin className="w-3 h-3" />
                  <span>Location Required</span>
                </span>
                {pendingJob.apply_url && pendingJob.apply_url !== 'N/A' && (
                  <a
                    href={pendingJob.apply_url}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center space-x-1 text-xs text-cyan-400 hover:text-cyan-300 underline font-mono"
                  >
                    <span>Posting</span>
                    <ExternalLink className="w-3 h-3" />
                  </a>
                )}
              </div>

              <div>
                <h3 className="text-base md:text-lg font-bold text-white tracking-tight">
                  {pendingJob.title || 'Target Role'}
                </h3>
                <p className="text-xs font-mono text-slate-300 mt-0.5">
                  {pendingJob.company || 'Target Company'}
                </p>
                {pendingJob.reason && (
                  <p className="text-xs text-amber-200/90 mt-2 leading-relaxed">
                    {pendingJob.reason}
                  </p>
                )}
              </div>

              <div className="space-y-2.5">
                <input
                  type="text"
                  value={locationInput}
                  onChange={(e) => setLocationInput(e.target.value)}
                  placeholder="Location (e.g., Markham, ON or San Francisco, CA)"
                  className="w-full px-3.5 py-2.5 bg-slate-950 border border-amber-500/40 rounded-xl text-xs font-mono text-slate-100 placeholder-slate-600 focus:outline-none focus:border-cyan-500"
                />

                {pendingBridge?.needs_description && (
                  <div className="space-y-1">
                    <p className="text-[11px] font-mono text-slate-400">
                      Automated scraping was blocked by the site. Paste the job description from your browser for better tailoring (optional):
                    </p>
                    <textarea
                      rows={5}
                      value={descriptionInput}
                      onChange={(e) => setDescriptionInput(e.target.value)}
                      placeholder="Paste job description here (optional)..."
                      className="w-full px-3.5 py-2.5 bg-slate-950 border border-sky-900/40 rounded-xl text-xs font-mono text-slate-100 placeholder-slate-600 focus:outline-none focus:border-cyan-500 resize-y"
                    />
                  </div>
                )}
              </div>

              <div className="flex items-center space-x-2 pt-1">
                <button
                  type="button"
                  onClick={() => handleSubmitLocation(false)}
                  disabled={submittingLocation}
                  className="flex-1 flex items-center justify-center space-x-2 py-2.5 px-4 bg-cyan-600 hover:bg-cyan-500 active:scale-95 text-slate-950 font-mono font-bold rounded-xl text-xs transition disabled:opacity-50"
                >
                  {submittingLocation ? (
                    <Loader2 className="w-4 h-4 animate-spin" />
                  ) : (
                    <Check className="w-4 h-4" />
                  )}
                  <span>Continue & Tailor</span>
                </button>
                <button
                  type="button"
                  onClick={() => handleSubmitLocation(true)}
                  disabled={submittingLocation}
                  className="px-3.5 py-2.5 bg-slate-900 hover:bg-slate-800 text-slate-300 border border-slate-700 font-mono text-xs rounded-xl transition disabled:opacity-50"
                >
                  Omit Location
                </button>
              </div>
            </div>
          </div>
        )}

        {/* STAGE 2: Single Tailored Application Review State */}
        {isPending && !isScreenBatch && !isNeedLocation && pendingBridge?.stage !== 'tailoring' && pendingJob && (
          <div className="space-y-4 pt-1">
            {/* Job Summary Banner */}
            <div className="bg-amber-950/20 border border-amber-500/30 rounded-xl p-3.5 space-y-1.5">
              <div className="flex items-center justify-between">
                <span className="text-[10px] font-mono uppercase tracking-wider text-amber-400 font-bold px-2 py-0.5 bg-amber-500/10 rounded">
                  {pendingJob.stage === 'screen' ? 'Pre-Screening' : 'Ready for Final Review'}
                </span>
                {pendingJob.apply_url && pendingJob.apply_url !== 'N/A' && (
                  <a
                    href={pendingJob.apply_url}
                    target="_blank"
                    rel="noreferrer"
                    className="flex items-center space-x-1 text-xs text-cyan-400 hover:text-cyan-300 underline font-mono"
                  >
                    <span>Posting</span>
                    <ExternalLink className="w-3 h-3" />
                  </a>
                )}
              </div>
              <h3 className="text-base md:text-lg font-bold text-white tracking-tight">
                {pendingJob.title || 'Software Role'}
              </h3>
              <p className="text-xs font-medium text-slate-300">
                {pendingJob.company || 'Unknown Organization'}
              </p>
            </div>

            {/* Application Documents */}
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <div className="text-[11px] font-mono uppercase tracking-wider text-slate-400">
                  Generated Documents
                </div>
                <button
                  type="button"
                  onClick={handleSaveCopy}
                  disabled={savingCopy || resolving}
                  title="Archive a company-named copy into output/saved/ so later runs don't overwrite it"
                  className={`flex items-center space-x-1.5 px-2.5 py-1 rounded-lg text-[11px] font-mono border transition disabled:opacity-50 ${
                    pendingJob.saved_copy
                      ? 'bg-emerald-950/50 border-emerald-500/40 text-emerald-300 hover:bg-emerald-900/50'
                      : 'bg-slate-950/80 border-cyan-500/40 text-cyan-300 hover:bg-cyan-950/50 hover:border-cyan-400'
                  }`}
                >
                  {savingCopy ? (
                    <Loader2 className="w-3 h-3 animate-spin" />
                  ) : pendingJob.saved_copy ? (
                    <BookmarkCheck className="w-3 h-3 text-emerald-400" />
                  ) : (
                    <BookmarkPlus className="w-3 h-3 text-cyan-400" />
                  )}
                  <span>{savingCopy ? 'Saving...' : pendingJob.saved_copy ? 'Saved Copy' : 'Save Copy'}</span>
                </button>
              </div>
              <div className="grid grid-cols-3 gap-2">
                <button
                  type="button"
                  onClick={() =>
                    openPreview(pendingJob.resume_pdf || pendingJob.cv_pdf || 'resume.pdf', 'Resume')
                  }
                  className="flex items-center justify-center space-x-1.5 py-2.5 px-2 rounded-xl bg-slate-950/70 border border-sky-900/40 hover:border-cyan-500/50 text-slate-200 text-xs font-mono transition"
                >
                  <FileText className="w-3.5 h-3.5 text-cyan-400" />
                  <span className="truncate">Resume</span>
                </button>
                <button
                  type="button"
                  onClick={() =>
                    openPreview(
                      pendingJob.cover_letter_pdf || pendingJob.cl_pdf || 'cover_letter.pdf',
                      'Cover_Letter'
                    )
                  }
                  className="flex items-center justify-center space-x-1.5 py-2.5 px-2 rounded-xl bg-slate-950/70 border border-sky-900/40 hover:border-cyan-500/50 text-slate-200 text-xs font-mono transition"
                >
                  <Mail className="w-3.5 h-3.5 text-cyan-400" />
                  <span className="truncate">Cover Letter</span>
                </button>
                <button
                  type="button"
                  onClick={() => openPreview(pendingJob.combined_pdf || 'combined.pdf', 'Combined')}
                  className="flex items-center justify-center space-x-1.5 py-2.5 px-2 rounded-xl bg-cyan-950/40 border border-cyan-500/40 hover:border-cyan-400 text-cyan-300 text-xs font-mono font-bold transition"
                >
                  <Files className="w-3.5 h-3.5 text-cyan-300" />
                  <span className="truncate">Combined</span>
                </button>
              </div>
            </div>

            {/* Actions */}
            <div className="grid grid-cols-2 gap-3 pt-1">
              <button
                type="button"
                onClick={() => handleResolve(true)}
                disabled={resolving}
                className="flex items-center justify-center space-x-2 py-3 px-4 rounded-xl bg-emerald-600 hover:bg-emerald-500 active:scale-95 text-white font-mono font-bold text-xs md:text-sm transition shadow-lg shadow-emerald-950/50 disabled:opacity-50"
              >
                {resolving && resolvingApprove ? (
                  <>
                    <Loader2 className="w-4 h-4 animate-spin" />
                    <span>UPLOADING TO SIMPLIFY...</span>
                  </>
                ) : (
                  <>
                    <Check className="w-4 h-4" />
                    <span>APPROVE & OPEN</span>
                  </>
                )}
              </button>
              <button
                type="button"
                onClick={() => handleResolve(false)}
                disabled={resolving}
                className="flex items-center justify-center space-x-2 py-3 px-4 rounded-xl bg-slate-900 hover:bg-rose-950/50 hover:text-rose-300 active:scale-95 text-slate-400 border border-slate-800 hover:border-rose-800/50 font-mono text-xs md:text-sm transition disabled:opacity-50"
              >
                <X className="w-4 h-4" />
                <span>SKIP JOB</span>
              </button>
            </div>
          </div>
        )}
      </section>

      {/* PDF Lightbox Modal */}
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
                  <span className="truncate">DOCUMENT PREVIEW (ZERO-LEAK)</span>
                </div>
                <div className="flex items-center space-x-1.5 sm:space-x-2 shrink-0">
                  <button
                    type="button"
                    onClick={handleDownloadPdf}
                    disabled={downloadingPdf}
                    className="flex items-center space-x-1 sm:space-x-1.5 px-2.5 py-1.5 rounded-lg bg-cyan-600 hover:bg-cyan-500 active:scale-95 text-slate-950 font-mono font-bold text-xs transition shadow-lg shadow-cyan-950/40 disabled:opacity-50"
                    title="Save PDF directly to device"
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
                title="Application PDF Viewer"
              />
            </div>
          </div>,
          document.body
        )}
    </>
  );
};
