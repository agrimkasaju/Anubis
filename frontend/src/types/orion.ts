export type MarketSession = 'Pre-market' | 'Regular' | 'After-hours' | 'Overnight 24H ATS' | string;

export interface PendingJob {
  company: string;
  title: string;
  apply_url: string;
  stage?: 'screen' | 'review' | string;
  reason?: string;
  resume_pdf?: string;
  resume_exists?: boolean;
  cover_letter_pdf?: string;
  combined_pdf?: string;
  cv_pdf?: string;
  cl_pdf?: string;
  saved_copy?: boolean;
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
  stage?: 'screen_batch' | 'review' | 'screen' | 'tailoring' | 'need_location' | string;
  status?: string;
  needs_description?: boolean;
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
  is_dip_regime?: boolean | null;
  price_regime?: string | null;
  portfolio_action?: string | null;
  exit_strategy?: any;
  trailing_stop_level?: number | null;
  hard_invalidation_level?: number | null;
  profit_target_t1?: number | null;
  profit_target_t2?: number | null;
  fundamentals?: any;
  qwen_synthesis?: any;
  ensemble?: any;
  vision_scores?: any;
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
  timestamp_str?: string;
  timestamp_epoch?: number | null;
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
  saved_copy?: boolean;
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

export type AssistantOrbState = 'idle' | 'searching' | 'awaiting_followup' | 'success' | 'error';

export interface AssistantAction {
  type: string;
  payload?: Record<string, unknown>;
}

export interface FollowupChip {
  label: string;
  message?: string;
  prefill?: string;
  action?: AssistantAction;
}

export interface CapabilityGroup {
  id: string;
  title: string;
  description: string;
  items: FollowupChip[];
}

export interface FlightPollStatus {
  date?: string;
  completed_slots?: string[];
  last_poll_timestamp?: string | null;
  schedule?: string[];
  quota_paused?: boolean;
  quota_pause_reason?: string | null;
  quota?: FlightQuotaStatus;
}

export type PreferredWindowBucket = 'beginning' | 'mid' | 'end';

export interface FlightPriceRangeBucket {
  bucket: PreferredWindowBucket;
  label: string;
  start_date: string;
  end_date: string;
  min_price: number | null;
  max_price: number | null;
  best_date: string | null;
  best_return_date: string | null;
  selected: boolean;
}

export interface FlightDiscountItem {
  carrier: string;
  program_name: string;
  category: string;
  promo_code?: string | null;
  summary: string;
  eligibility: string;
  official_url?: string | null;
  web_lookup_url?: string | null;
  coupon_lookup_url?: string | null;
  eligible_highlight?: boolean;
}

export interface FlightQuotaStatus {
  month: string;
  monthly_limit: number;
  poll_budget_limit: number;
  used: number;
  poll_used: number;
  interactive_used: number;
  remaining: number;
  poll_remaining: number;
  exhausted: boolean;
  poll_paused?: boolean;
  last_error?: string | null;
}

export type AssistantPersona = 'orion' | 'noiro';

export interface NoiroHealthStatus {
  online: boolean;
  url: string;
  model: string;
  error?: string | null;
}

export interface AssistantCapabilitiesResponse {
  groups: CapabilityGroup[];
  active_trackers_count: number;
  poll_status: FlightPollStatus;
  noiro_status?: NoiroHealthStatus;
}

export interface FlightTopDate {
  date: string;
  return_date?: string | null;
  grid_price: number;
}

export interface FlightOptionCard {
  airline: string;
  departure: string;
  arrival: string;
  duration: string;
  stops: number;
  price: string;
  currency?: string;
  layover?: string;
  separate_tickets?: boolean;
}

export interface FlightSearchCardData {
  status: string;
  mode: 'exact' | 'range' | 'cached' | string;
  provider?: string;
  summary: string;
  route?: {
    origin?: string;
    destination?: string;
    route_note?: string | null;
    horizon_note?: string | null;
    baggage_note?: string | null;
  };
  search_params?: Record<string, unknown>;
  price_band?: {
    min: number;
    low_ceiling: number;
    median: number;
    max: number;
    currency: string;
  } | null;
  best_option?: {
    date: string;
    return_date?: string | null;
    price: string;
    price_int: number;
    airline: string;
    stops: number;
    duration: string;
    separate_tickets?: boolean;
    page_url?: string;
  } | null;
  preferred_window?: PreferredWindowBucket | null;
  price_ranges?: FlightPriceRangeBucket[];
  top_dates?: FlightTopDate[];
  top_options?: FlightOptionCard[];
  discounts?: FlightDiscountItem[];
  page_url?: string;
}

export interface FlightTrackerItem {
  id: string;
  status: string;
  mode: 'exact' | 'flexible' | string;
  trip_type: 'one_way' | 'round_trip' | string;
  provider?: string;
  origin: string;
  destination: string;
  date: string;
  return_date?: string | null;
  window_start?: string;
  window_end?: string;
  trip_days?: number | null;
  best_date?: string;
  best_return_date?: string | null;
  baseline_price: number;
  lowest_seen_price: number;
  price_drop_total: number;
  price_band_low?: number | null;
  price_band_high?: number | null;
  currency: string;
  best_airline: string;
  best_page_url?: string | null;
  carry_on: number;
  checked_bags: number;
  baggage_note?: string | null;
  last_polled?: string | null;
  expires_at: string;
  history_count: number;
  preferred_window?: PreferredWindowBucket | null;
  price_ranges?: FlightPriceRangeBucket[];
  discounts?: FlightDiscountItem[];
}

export interface WebLinkItem {
  title: string;
  url: string;
  domain?: string;
  snippet?: string;
}

export type AssistantCardPayload =
  | {
      type: 'flight_search';
      data: FlightSearchCardData;
    }
  | {
      type: 'flight_trackers';
      trackers: FlightTrackerItem[];
      poll_status?: FlightPollStatus;
    }
  | {
      type: 'web_links';
      query?: string;
      primary_label?: string;
      links: WebLinkItem[];
    };

export interface AssistantChatResponse {
  status: 'completed' | 'running' | 'error' | string;
  task_id?: string;
  assistant_state?: AssistantOrbState;
  persona?: AssistantPersona;
  mood?: string;
  latest_progress?: string;
  message?: string;
  card?: AssistantCardPayload;
  followups?: FollowupChip[];
}

export interface AssistantTaskResponse {
  task_id: string;
  status: 'running' | 'completed' | 'error' | string;
  latest_progress: string;
  progress_log: string[];
  elapsed_sec: number;
  result?: AssistantChatResponse | null;
  error?: string | null;
}

export interface AssistantMessage {
  id: string;
  role: 'user' | 'assistant';
  persona?: AssistantPersona;
  mood?: string;
  text: string;
  card?: AssistantCardPayload;
  followups?: FollowupChip[];
  timestamp: number;
}
