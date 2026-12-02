export type MarketSession = 'Pre-market' | 'Regular' | 'After-hours' | 'Overnight 24H ATS' | string;

export interface PendingJob {
  company: string;
  title: string;
  apply_url: string;
  stage?: 'screen' | 'review' | string;
  resume_pdf?: string;
  resume_exists?: boolean;
  cover_letter_pdf?: string;
  combined_pdf?: string;
  cv_pdf?: string;
  cl_pdf?: string;
  [key: string]: unknown;
}

export interface CandidateJob {
  job_key: string;
  id?: string;
  company: string;
  title: string;
  location?: string;
  url?: string;
  terms?: string[];
  category?: string;
  date_posted?: number;
  date_updated?: number;
  date_display?: string;
  age_days?: number;
  age_label?: string;
  index?: number;
}

export interface TailoringStatus {
  running: boolean;
  status_text: string;
  current_job?: string;
  progress?: string;
  model?: string;
}

export interface JobPendingResponse {
  pending: boolean;
  stage?: 'screen_batch' | 'review' | 'screen' | 'tailoring' | string;
  status?: string;
  selected_key?: string;
  tailoring_status?: TailoringStatus | null;
  job?: PendingJob;
  candidates?: CandidateJob[];
  count?: number;
}

export interface PipelineStatus {
  running: boolean;
  status_text: string;
  current_job?: string;
  progress?: string;
  pid?: number;
  timestamp?: number;
}

export interface StockData {
  symbol: string;
  stance: string;
  composite_score?: number | null;
  rsi_14?: number | null;
  drawdown_2w_pct?: number | null;
  exhaustion_label?: string;
  fundamentals?: any;
  qwen_synthesis?: any;
  ensemble?: any;
  price: number | null;
  range: string;
  news_call: string;
  raw_analysis: string;
  chart_url: string;
  market_session?: MarketSession;
  regular_price?: number | null;
  overnight_futures?: string;
  sma_50?: number | null;
  sma_200?: number | null;
  thinking_process?: string;
}

export interface SearchResult {
  query: string;
  result: string;
  error?: string;
}

export interface SystemMeta {
  tailscaleAddr: string;
  remoteLlmHost: string;
  isAuthed: boolean;
}

export type ContactCategory = 'recruiter' | 'hiring_manager' | 'engineer' | 'leadership';
export type EmailConfidence = 'publicly_listed' | 'pattern_inferred';

export interface OutreachEmailItem {
  email: string;
  confidence: EmailConfidence;
  note?: string | null;
}

export interface OutreachContact {
  name: string;
  role_title: string;
  category: ContactCategory;
  persona_label?: string;
  team?: string;
  location?: string;
  best_target?: boolean;
  why?: string | null;
  linkedin_url: string;
  match_hook?: string | null;
  email?: string | null;
  email_confidence?: EmailConfidence | null;
}

export interface SimplifyUploadResult {
  status: string;
  ok: boolean;
  source_pdf?: string;
  uploaded_filename?: string;
  sha256?: string;
  duration_ms?: number;
  message?: string;
  needs_login?: boolean;
  timestamp?: number;
}

export interface SimplifyStatus {
  configured: boolean;
  auto_upload: boolean;
  upload_filename: string;
  login_in_progress: boolean;
}

export interface JobHistoryItem {
  job_key: string;
  company: string;
  title: string;
  location?: string;
  apply_url?: string;
  status: 'applied' | 'skipped' | string;
  timestamp: number;
  iso_date?: string;
  stage?: string;
  resume_pdf?: string;
  resume_exists?: boolean;
  cover_letter_pdf?: string;
  combined_pdf?: string;
  simplify_upload?: SimplifyUploadResult | null;
  company_domain?: string | null;
  outreach_cached_at?: number | null;
  outreach_schema_version?: number;
  outreach_emails?: OutreachEmailItem[];
  contacts?: OutreachContact[];
}

export interface JobContactsResponse {
  ok: boolean;
  job_key: string;
  company_domain?: string | null;
  outreach_cached_at: number;
  outreach_schema_version?: number;
  outreach_emails: OutreachEmailItem[];
  contacts: OutreachContact[];
  cached: boolean;
}

export interface JobHistoryResponse {
  applied: JobHistoryItem[];
  skipped: JobHistoryItem[];
}
