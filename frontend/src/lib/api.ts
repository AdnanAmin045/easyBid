"use client";

import { useCallback, useEffect, useState } from "react";

const BASE = (process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000").replace(/\/$/, "");
const TOKEN_KEY = "easybid_token";

export const getToken = () => (typeof window === "undefined" ? null : localStorage.getItem(TOKEN_KEY));
export const setToken = (token: string) => localStorage.setItem(TOKEN_KEY, token);
export const clearToken = () => localStorage.removeItem(TOKEN_KEY);

function errorMessage(body: unknown, status: number): string {
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    return detail.map((d) => `${(d.loc ?? []).slice(1).join(".")}: ${d.msg}`).join("; ");
  }
  return `Request failed (${status})`;
}

export async function api<T>(path: string, init: { method?: string; body?: unknown } = {}): Promise<T> {
  const token = getToken();
  let res: Response;
  try {
    res = await fetch(`${BASE}/api${path}`, {
      method: init.method ?? "GET",
      headers: {
        ...(init.body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
    });
  } catch {
    throw new Error(`Cannot reach the API at ${BASE}`);
  }
  if (res.status === 401 && path !== "/auth/login") {
    clearToken();
    // A full reload, so no page keeps state from the expired session.
    // eslint-disable-next-line @next/next/no-location-assign-relative-destination
    window.location.href = "/login";
    throw new Error("Session expired");
  }
  if (res.status === 204) return undefined as T;
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new Error(errorMessage(body, res.status));
  return body as T;
}

/**
 * Load a GET endpoint; `reload()` fetches it again. Pass null to skip.
 *
 * `loading` is true until there is a result to show. `fetching` is true whenever a request is in flight,
 * which includes a reload and, with `keepPrevious`, a move to another path while the last result stays on screen.
 */
export function useApi<T>(path: string | null, options: { keepPrevious?: boolean } = {}) {
  const keepPrevious = options.keepPrevious ?? false;
  const [state, setState] = useState<{ path?: string; data?: T; error?: string }>({});
  const [version, setVersion] = useState(0);
  const [settled, setSettled] = useState("");
  const request = `${version}:${path}`;

  useEffect(() => {
    if (!path) return;
    let alive = true;
    api<T>(path)
      .then((data) => alive && setState({ path, data }))
      .catch(
        (e: Error) =>
          alive && setState((s) => ({ data: keepPrevious || s.path === path ? s.data : undefined, path, error: e.message })),
      )
      .finally(() => alive && setSettled(request));
    return () => {
      alive = false;
    };
  }, [path, request, keepPrevious]);

  const reload = useCallback(() => setVersion((v) => v + 1), []);
  // `data` can legitimately be null (an endpoint with nothing to return), so this is tracked by path.
  const showing = state.path === path || (keepPrevious && state.path !== undefined);
  return {
    data: showing ? state.data : undefined,
    error: state.path === path ? state.error : undefined,
    loading: path !== null && !showing,
    fetching: path !== null && settled !== request,
    reload,
  };
}

export type Mode = "manual" | "semi" | "auto";
export type PromptKind = "selection" | "proposal";

export interface Settings {
  paused: boolean;
  mode: Mode;
  poll_interval_seconds: number;
  max_projects_per_cycle: number;
  daily_bid_cap: number;
  semi_auto_min_score: number;
  skill_ids: number[];
  skill_names: string[];
  min_skill_matches: number;
  min_skill_match_percent: number;
  blocked_skill_ids: number[];
  blocked_skill_names: string[];
  project_types: ("fixed" | "hourly")[];
  currencies: string[];
  languages: string[];
  min_fixed_budget: number;
  min_hourly_rate: number;
  max_bid_count: number;
  max_age_minutes: number;
  min_score: number;
  exclude_keywords: string[];
  exclude_countries: string[];
  skip_upgrades: string[];
  client_payment_verified: boolean;
  client_min_hires: number;
  client_min_rating: number;
  client_identity_verified: boolean;
  client_email_verified: boolean;
  client_deposit_made: boolean;
  fixed_budget_position: number;
  hourly_rate: number;
  default_period_days: number;
  hourly_weekly_hours: number;
  milestone_percentage: number;
  selection_model: string;
  proposal_model: string;
  selection_fallback_models: string[];
  proposal_fallback_models: string[];
  proposal_min_chars: number;
  proposal_max_chars: number;
}

export interface Proposal {
  id: number;
  project_id: number;
  prompt_id: number | null;
  text: string;
  amount: number;
  period: number;
  model: string;
  status: string;
  auto: boolean;
  error: string | null;
  freelancer_bid_id: number | null;
  bid_status: string | null;
  created_at: string;
  sent_at: string | null;
}

export interface ClientInfo {
  payment_verified?: boolean;
  email_verified?: boolean;
  phone_verified?: boolean;
  identity_verified?: boolean;
  deposit_made?: boolean;
  hires?: number;
  rating?: number;
  completion_rate?: number;
  username?: string;
  country?: string;
  country_code?: string;
}

export interface Project {
  id: number;
  title: string;
  description: string;
  url: string;
  type: "fixed" | "hourly";
  currency: string;
  budget_min: number | null;
  budget_max: number | null;
  weekly_hours: number | null;
  bid_count: number;
  bid_avg: number | null;
  skills: string[];
  skill_ids: number[];
  language: string | null;
  upgrades: string[];
  client_info?: ClientInfo;
  submitted_at: string | null;
  status: string;
  score: number | null;
  reason: string | null;
  created_at: string;
  proposal?: Proposal | null;
}

export interface ProposalWithProject extends Proposal {
  project: Project;
}

export interface Prompt {
  id: number;
  kind: PromptKind;
  version: number;
  content: string;
  note: string;
  is_active: boolean;
  created_at: string;
}

export interface PromptTest {
  apply: boolean | null;
  reason: string | null;
  text: string | null;
  chars: number | null;
  amount: number | null;
  period: number | null;
}

export interface ProfileItem {
  id: number;
  kind: "bio" | "skill" | "project" | "link";
  title: string;
  content: string;
  is_active: boolean;
}

export interface Skill {
  id: number;
  name: string;
}

export interface Account {
  id: number;
  username: string;
  display_name: string | null;
  skills: Skill[];
}

export interface Stats {
  paused: boolean;
  mode: Mode;
  skills_selected: number;
  ai_problem: string | null;
  proposal_prompt_active: boolean;
  last_cycle: string | null;
  account: {
    username?: string;
    membership?: string | null;
    bids_remaining?: number | null;
    balance_usd?: number | null;
    preferred_freelancer?: boolean;
    freelancer_verified?: boolean;
    identity_verified?: boolean;
    payment_verified?: boolean;
  };
  account_problem: string | null;
  waiting: string | null;
  scheduler_running: boolean;
  projects_24h: Record<string, number>;
  proposals: Record<string, number>;
  sent_today: number;
  daily_bid_cap: number;
  awarded: number;
  prompts: { version: number; is_active: boolean; sent: number; awarded: number }[];
}

export interface LogEntry {
  id: number;
  level: string;
  event: string;
  message: string;
  project_id: number | null;
  created_at: string;
}

export function budgetLabel(p: Project): string {
  const range = p.budget_min && p.budget_max ? `${p.budget_min}–${p.budget_max}` : `${p.budget_max ?? p.budget_min ?? "?"}`;
  return `${range} ${p.currency}${p.type === "hourly" ? "/hr" : ""}`;
}

export function timeAgo(iso: string | null): string {
  if (!iso) return "never";
  const minutes = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${minutes} min ago`;
  if (minutes < 1440) return `${Math.round(minutes / 60)} h ago`;
  return `${Math.round(minutes / 1440)} d ago`;
}

export interface Page<T> {
  items: T[];
  total: number;
  page: number;
  page_size: number;
  pages: number;
}

/** Build "/path?a=1&b=2", leaving out empty values. */
export function withQuery(path: string, params: Record<string, string | number | null | undefined>): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== null && value !== undefined && value !== "") query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

/**
 * One page of a list endpoint, with its search text and filters.
 * Changing the search or a filter goes back to page 1.
 */
export function usePaged<T>(path: string, options: { pageSize?: number; filters?: Record<string, string> } = {}) {
  const { pageSize = 20, filters = {} } = options;
  const [page, setPage] = useState(1);
  const [q, setQ] = useState("");
  const scope = JSON.stringify(filters);
  const [seenScope, setSeenScope] = useState(scope);
  if (seenScope !== scope) {
    setSeenScope(scope);
    setPage(1);
  }

  const search = useCallback((text: string) => {
    setQ(text);
    setPage(1);
  }, []);

  // The previous page stays on screen while the next one loads, so the list never blanks out.
  const result = useApi<Page<T>>(withQuery(path, { ...filters, q, page, page_size: pageSize }), { keepPrevious: true });
  // A page can empty out after an action (approve, delete); step back instead of showing nothing.
  const lastPage = result.data?.pages;
  if (lastPage !== undefined && page > lastPage) setPage(lastPage);

  return { ...result, page, setPage, q, search };
}

// --- contests -------------------------------------------------------------------

export interface ContestOption {
  name: string;
  idea: string;
  text: string;
  svg: string;
}

export interface ContestDraft {
  deliverable: "text" | "vector" | "plan";
  summary: string;
  requirements: string[];
  steps: string[];
  warnings: string[];
  entry_title: string;
  entry_description: string;
  options: ContestOption[];
}

export type ContestStatus = "new" | "drafted" | "submitted" | "won" | "lost" | "dismissed";

export interface Contest {
  id: number;
  title: string;
  description: string;
  url: string;
  type: string;
  currency: string;
  prize: number;
  prize_usd: number;
  skills: string[];
  categories: string[];
  upgrades: string[];
  entry_count: number;
  ai_forbidden: boolean;
  posted_at: string | null;
  ends_at: string | null;
  status: ContestStatus;
  draft: ContestDraft | null;
  drafted_at: string | null;
  notes: string;
}

export interface ContestSettings {
  auto_fetch: boolean;
  interval_minutes: number;
  auto_draft: boolean;
  auto_draft_min_prize_usd: number;
  auto_draft_guaranteed_only: boolean;
  auto_drafts_per_day: number;
  alerts: boolean;
  alert_min_prize_usd: number;
  alert_guaranteed_only: boolean;
}

export interface ContestSummary {
  open: number;
  drafted: number;
  submitted: number;
  won: number;
  won_usd: number;
  last_fetched_at: string | null;
  last_error: string;
  settings: ContestSettings;
}

// --- Jobs service ---------------------------------------------------------------

export type ApplicationStatus = "draft" | "sending" | "sent" | "failed";

export interface EmailCheck {
  email: string;
  valid: boolean;
  reason: string;
  applied_before: string | null;
}

export interface Extraction {
  company: string;
  role: string;
  location: string;
  work_mode: string;
  recipient_name: string;
  apply_via: "email" | "link" | "unknown";
  apply_link: string;
  apply_instructions: string[];
  required_skills: string[];
  deadline: string;
  emails: EmailCheck[];
  warning: string;
}

export interface Resume {
  id: number;
  name: string;
  filename: string;
  content_type: string;
  size: number;
  is_default: boolean;
  created_at: string;
}

export interface ApplicationBrief {
  id: number;
  status: ApplicationStatus;
  company: string;
  role: string;
  location: string;
  to_email: string;
  subject: string;
  error: string | null;
  sent_at: string | null;
  created_at: string;
  outcome: "" | "replied" | "bounced";
}

export interface Application extends ApplicationBrief {
  source_text: string;
  details: Extraction;
  cc: string[];
  body: string;
  resume_id: number | null;
  resume: Resume | null;
  prompt_id: number | null;
  model: string;
  gmail_account_id: number | null;
  gmail_thread_id: string | null;
  followups: FollowUp[];
  followups_sent: number;
  followup_note: string | null;
  last_contact_at: string | null;
}

export interface JobSettings {
  sender_name: string;
  signature: string;
  model: string;
  daily_send_limit: number;
  email_min_chars: number;
  email_max_chars: number;
  duplicate_window_days: number;
  default_followups: FollowUp[];
}

export interface GmailAccount {
  id: number;
  email: string;
  kind: "gmail" | "smtp" | "alias";
  parent_id: number | null;
  smtp_host: string;
  is_default: boolean;
  sender_name: string;
  signature: string;
  connected_at: string;
}

export interface SendAs {
  email: string;
  name: string;
  verified: boolean;
  added: boolean;
}

export interface GmailStatus {
  configured: boolean;
  connected: boolean;
  email: string | null;
  connected_at: string | null;
  accounts: GmailAccount[];
}

export interface JobProfileItem {
  id: number;
  kind: "summary" | "experience" | "project" | "skill" | "education" | "link";
  title: string;
  content: string;
  is_active: boolean;
}

export interface JobsOverview {
  gmail: { configured: boolean; connected: boolean; email: string | null };
  ai_problem: string | null;
  prompt_active: boolean;
  profile_items: number;
  resumes: number;
  sent_today: number;
  daily_send_limit: number;
  counts: Partial<Record<ApplicationStatus, number>>;
  recent: ApplicationBrief[];
}

/** Upload a file with the session token; `api()` only sends JSON. */
export async function upload<T>(path: string, form: FormData): Promise<T> {
  const token = getToken();
  let res: Response;
  try {
    res = await fetch(`${BASE}/api${path}`, {
      method: "POST",
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      body: form,
    });
  } catch {
    throw new Error(`Cannot reach the API at ${BASE}`);
  }
  const body = await res.json().catch(() => null);
  if (!res.ok) throw new Error(errorMessage(body, res.status));
  return body as T;
}

/** Download a protected file and hand it to the browser. */
export async function download(path: string, filename: string): Promise<void> {
  const token = getToken();
  const res = await fetch(`${BASE}/api${path}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
  if (!res.ok) throw new Error(`Download failed (${res.status})`);
  const url = URL.createObjectURL(await res.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export function fileSize(bytes: number): string {
  return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;
}

export function gmailThreadUrl(threadId: string): string {
  return `https://mail.google.com/mail/u/0/#all/${threadId}`;
}

// --- Outreach service -------------------------------------------------------------

export type CampaignStatus = "draft" | "running" | "paused" | "completed" | "cancelled";
export type RecipientStatus = "pending" | "sending" | "sent" | "replied" | "bounced" | "failed" | "skipped";

export interface FollowUp {
  days: number;
  subject: string;
  body: string;
  attach_resume: boolean;
}

export interface CampaignInput {
  name: string;
  mode: "template" | "ai";
  subject_template: string;
  body_template: string;
  ai_brief: string;
  footer: string;
  append_signature: boolean;
  resume_id: number | null;
  attach_first: boolean;
  gmail_account_id: number | null;
  min_delay_seconds: number;
  max_delay_seconds: number;
  daily_limit: number;
  window_start_hour: number;
  window_end_hour: number;
  timezone: string;
  weekdays_only: boolean;
  ramp_up: boolean;
  followups: FollowUp[];
  // Days before the follow-ups written in the recipient sheet: [after the first email, after the first follow-up].
  sheet_followup_days: number[];
}

export interface CampaignListItem {
  id: number;
  name: string;
  status: CampaignStatus;
  pause_reason: string;
  mode: "template" | "ai";
  started_at: string | null;
  finished_at: string | null;
  created_at: string;
  counts: Partial<Record<RecipientStatus, number>>;
}

export interface Campaign extends CampaignListItem, CampaignInput {
  resume: Resume | null;
  next_send_at: string | null;
  sent_24h: number;
  followups_sent: number;
  followups_scheduled: number;
  waiting: string | null;
  columns: string[];
}

export interface OutreachRecipient {
  id: number;
  email: string;
  name: string;
  company: string;
  fields: Record<string, string>;
  subject: string;
  body: string;
  status: RecipientStatus;
  attempts: number;
  error: string | null;
  sent_at: string | null;
  last_contact_at: string | null;
  followups_sent: number;
  followup_bodies: string[];
  gmail_thread_id: string | null;
  created_at: string;
}

export type LeadStage = "new" | "interested" | "meeting" | "proposal" | "won" | "lost";

export interface Lead {
  id: number;
  campaign_id: number;
  campaign_name: string;
  email: string;
  name: string;
  company: string;
  stage: LeadStage;
  stage_by: "ai" | "you" | "";
  stage_at: string | null;
  notes: string;
  value: number | null;
  last_reply_at: string | null;
  remind_at: string | null;
  reminder_due: boolean;
  gmail_thread_id: string | null;
  last_message: string;
  last_intent: string;
  open_replies: number;
}

export interface LeadDetail extends Lead {
  first_subject: string;
  first_sent_at: string | null;
  messages: { direction: "in" | "out"; from_email: string; subject: string; body: string; at: string; reply_id: number | null; status: string }[];
}

export interface LeadSummary {
  counts: Record<LeadStage, number>;
  active: number;
  due: number;
  pipeline_value: number;
  won_value: number;
}

export interface ValidateResult {
  checked: number;
  removed: number;
  unverified: number;
  removed_list: { campaign_id: number; campaign: string; email: string; reason: string }[];
}

export interface ImportResult {
  added: number;
  updated: number;
  held_back: number;
  rejected: { line: number; value: string; reason: string }[];
  rejected_total: number;
  with_own_content: number;
  with_followups: number;
  warnings: string[];
  columns: string[];
}

export interface CampaignCheck {
  ready: boolean;
  blockers: string[];
  warnings: string[];
  pending: number;
  with_missing: number;
  missing_examples: { id: number; email: string; missing: string[] }[];
  estimated_days: number;
}

export interface EmailPreview {
  recipient_id: number;
  email: string;
  subject: string;
  body: string;
  missing: string[];
  own_content: boolean;
  step: number;
}

export interface OutreachTemplate {
  id: number;
  name: string;
  subject: string;
  body: string;
  updated_at: string;
}

export interface OutreachSettings {
  daily_limit: number;
  min_gap_seconds: number;
  skip_recent_days: number;
  bounce_pause_percent: number;
  model: string;  default_min_delay_seconds: number;
  default_max_delay_seconds: number;
  default_campaign_daily_limit: number;
  default_window_start_hour: number;
  default_window_end_hour: number;
  default_timezone: string;
  default_weekdays_only: boolean;
  default_ramp_up: boolean;
  default_first_followup_days: number;
  default_next_followup_days: number;
  reply_mode: ReplyMode;
  reply_instructions: string;
  reply_daily_limit: number;
  reply_max_auto_per_person: number;
  reply_delay_minutes: number;
}

export type ReplyMode = "off" | "draft" | "auto_safe";

export type ReplyStatus =
  | "new"
  | "drafted"
  | "needs_human"
  | "closed"
  | "sending"
  | "sent"
  | "failed"
  | "answered"
  | "dismissed";

/** A message somebody wrote back to a campaign email, with the answer the assistant prepared. */
export interface OutreachReply {
  id: number;
  recipient_id: number;
  campaign_id: number;
  campaign_name: string;
  email: string;
  recipient_name: string;
  company: string;
  from_email: string;
  subject: string;
  body: string;
  received_at: string;
  status: ReplyStatus;
  intent: string;
  reason: string;
  confidence: number;
  draft_subject: string;
  draft_body: string;
  auto_safe: boolean;
  auto: boolean;
  error: string | null;
  send_after: string | null;
  sent_at: string | null;
  created_at: string;
}

export interface ReplyTurn {
  who: "them" | "you";
  at: string | null;
  subject: string;
  text: string;
}

export interface OutreachReplyDetail extends OutreachReply {
  history: ReplyTurn[];
}

export interface ReplySummary {
  waiting: number;
  drafted: number;
  needs_human: number;
  failed: number;
  sent_24h: number;
}

export interface Suppression {
  id: number;
  email: string;
  reason: string;
  created_at: string;
}

export interface OutreachOverview {
  gmail: { configured: boolean; connected: boolean; email: string | null };
  ai_problem: string | null;
  sent_24h: number;
  daily_limit: number;
  campaigns: Partial<Record<CampaignStatus, number>>;
  recipients: Partial<Record<RecipientStatus, number>>;
  suppressed: number;
  replies_waiting: number;
  recent: CampaignListItem[];
}

/** Total of the recipients that already had an email delivered. */
export function deliveredCount(counts: Partial<Record<RecipientStatus, number>>): number {
  return (counts.sent ?? 0) + (counts.replied ?? 0) + (counts.bounced ?? 0);
}

export function totalCount(counts: Partial<Record<RecipientStatus, number>>): number {
  return Object.values(counts).reduce((sum, n) => sum + (n ?? 0), 0);
}

// --- LinkedIn --------------------------------------------------------------------------

export type LinkedInTarget = "personal" | "company";

export interface LinkedInTargetSettings {
  enabled: boolean;
  auto_approve: boolean;
  post_time: string;
  days: number[];
  voice: string;
  about: string;
  audience: string;
  first_comment: string;
  poster: "auto" | "always" | "never";
  notes: string;
}

export interface LinkedInPillar {
  name: string;
  instruction: string;
}

export interface LinkedInPrompts {
  writer_style: string;
  planner_guidance: string;
  poster_guidance: string;
  personal_pillars: LinkedInPillar[];
  company_pillars: LinkedInPillar[];
}

export interface LinkedInDefaults {
  settings: LinkedInSettings;
  prompts: {
    writer_style: string;
    planner_guidance: string;
    poster_guidance: string;
    pillars: Record<LinkedInTarget, LinkedInPillar[]>;
    locked_rules: string;
  };
}

export interface LinkedInSettings {
  timezone: string;
  generate_time: string;
  model: string;
  fallback_models: string[];
  brand_name: string;
  website: string;
  website_url: string;
  fields: string[];
  brand_primary: string;
  brand_accent: string;
  prompts: LinkedInPrompts;
  personal_name: string;
  personal_title: string;
  personal_primary: string;
  personal_accent: string;
  mentions: Record<string, string>;
  company_page_id: string;
  draft_without_connection: boolean;
  personal: LinkedInTargetSettings;
  company: LinkedInTargetSettings;
}

export interface LinkedInAccount {
  target: LinkedInTarget;
  configured: boolean;
  connected: boolean;
  name: string;
  author_urn: string;
  expires_at: string | null;
  days_left: number | null;
  problem: string;
}

export interface LinkedInOverview {
  accounts: LinkedInAccount[];
  counts: Record<string, Record<string, number>>;
  today: Record<string, number>;
  redirect_uri: string;
  settings: LinkedInSettings;
  now_local: string;
  warnings: { level: "error" | "warning"; target: LinkedInTarget; message: string }[];
}

export interface PosterPoint {
  title: string;
  text: string;
}

export interface PosterSpec {
  template: "points" | "stat" | "statement" | "compare" | "checklist" | "flow" | "grid";
  kicker: string;
  headline: string;
  points: PosterPoint[];
  stat: string;
  stat_label: string;
  caption: string;
  footer: string;
}

export interface LinkedInPost {
  id: number;
  target: LinkedInTarget;
  post_date: string;
  slot: number;
  pillar: string;
  topic: string;
  text: string;
  first_comment: string;
  poster_spec: PosterSpec | null;
  has_poster: boolean;
  alt_text: string;
  signals: { why_now?: string; angle?: string; sources?: { title: string; url: string }[]; via?: string };
  status: "draft" | "approved" | "posting" | "posted" | "failed" | "rejected";
  scheduled_for: string | null;
  posted_at: string | null;
  linkedin_urn: string;
  linkedin_url: string;
  error: string;
  created_at: string;
}

export interface LinkedInIdea {
  topic: string;
  angle: string;
  why_now: string;
  pillar: string;
}

export interface LinkedInResearch {
  found: boolean;
  day?: string;
  digest?: string;
  sources?: { title: string; url: string }[];
  via?: string;
  fetched_at?: string | null;
}

/** An authenticated image (the API wants the bearer token, which an <img> tag cannot send) as an object URL. */
export function useBlobUrl(path: string | null, version: unknown = 0): string | null {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    if (!path) return;
    let alive = true;
    let made: string | null = null;
    const token = getToken();
    fetch(`${BASE}/api${path}`, { headers: token ? { Authorization: `Bearer ${token}` } : {} })
      .then((r) => (r.ok ? r.blob() : null))
      .then((blob) => {
        if (!alive) return;
        made = blob ? URL.createObjectURL(blob) : null;
        setUrl(made);
      })
      .catch(() => alive && setUrl(null));
    return () => {
      alive = false;
      if (made) URL.revokeObjectURL(made);
    };
  }, [path, version]);
  return path ? url : null;
}

export async function apiBlob(path: string, init: { method?: string; body?: unknown } = {}): Promise<Blob> {
  const token = getToken();
  const res = await fetch(`${BASE}/api${path}`, {
    method: init.method ?? "GET",
    headers: { ...(init.body !== undefined ? { "Content-Type": "application/json" } : {}), ...(token ? { Authorization: `Bearer ${token}` } : {}) },
    body: init.body !== undefined ? JSON.stringify(init.body) : undefined,
  });
  if (!res.ok) throw new Error(errorMessage(await res.json().catch(() => null), res.status));
  return res.blob();
}

export async function apiUpload(path: string, file: File): Promise<void> {
  const token = getToken();
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`${BASE}/api${path}`, { method: "POST", headers: token ? { Authorization: `Bearer ${token}` } : {}, body: form });
  if (!res.ok) throw new Error(errorMessage(await res.json().catch(() => null), res.status));
}
