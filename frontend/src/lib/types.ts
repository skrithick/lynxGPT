// The answers of the API, as jobs/routes.py, nitt/routes.py and the routes.py of lynxlib/accounts/ and
// lynxlib/alerts/ give them.

export interface Job {
  id: string;
  title: string;
  company: string;
  location: string | null;
  job_type: string | null;
  salary_text: string | null;
  salary_min: number | null;
  salary_max: number | null;
  salary_currency: string | null;
  salary_period: string | null;
  posted_at: string | null;
  posted_or_older: boolean;
  remote: boolean;
  country: string;
  url: string;
  first_seen_at: string;
  is_active: boolean;
  site: string;
  cities: string[];
  work_mode: string | null;
  category: string | null;
  experience_min: number | null;
  experience_max: number | null;
  skills: string[];
  summary: string | null;
  fresher: boolean;
  closes_on: string | null;
  industry: string | null;
}

export type Facets = Record<string, [value: string, count: number][]>;

export interface JobPage {
  items: Job[];
  total: number;
  limit: number;
  offset: number;
  took_ms: number;
  corrected: string | null;
  facets: Facets | null;
}

export interface JobChange {
  id: number;
  kind: string;
  reactivated: boolean;
  diff: Record<string, unknown>;
  created_at: string;
}

export interface JobDetail extends Job {
  description: string | null;
  education: string | null;
  degree: string | null;
  branches: string[];
  benefits: string[];
  shift: string | null;
  travel: boolean | null;
  relocation: boolean | null;
  cgpa_min: number | null;
  marks_min: number | null;
  grad_years: number[];
  walk_in: boolean | null;
  women: boolean | null;
  key_duties: string[];
  key_needs: string[];
  experience_level: string | null;
  changes: JobChange[];
  similar: Job[];
}

export interface Suggestion {
  kind: string;
  text: string;
}

export interface Stats {
  jobs: number;
  companies: number;
  added_today: number;
  synced_at: string | null;
}

export interface TrackerFields {
  company?: string | null;
  role_keywords?: string[];
  location?: string | null;
  job_type?: string | null;
  experience_level?: string | null;
  skills?: string[];
  min_salary?: number | null;
  remote?: boolean | null;
  active?: boolean;
  email_enabled?: boolean;
  inapp_enabled?: boolean;
}

export interface Tracker extends Required<TrackerFields> {
  id: number;
  created_at: string;
}

export interface NotificationStatus {
  enrolled: boolean;
  watermark: string | null;
  next_digest_at: string | null;
  last_digest: { status: string; job_count: number; created_at: string } | null;
  email_enabled: boolean;
}

export type SiteState = "waiting" | "approved" | "failed" | "done";

export interface FailedSite {
  slug: string;
  company: string;
  url: string;
  state: string;
  reason: string | null;
  fail_streak: number;
  last_run_at: string | null;
  note: string | null;
}

export interface FailedSites {
  items: FailedSite[];
  total: number;
  counts: Record<string, number>;
}

export interface Source {
  type: string;
  title: string;
  url: string | null;
}

export interface Answer {
  answer: string;
  sources: Source[];
}

export interface Turn {
  question: string;
  answer: string;
}

export interface Notice {
  id: number;
  canonical_url: string;
  title: string;
  published_at: string | null;
  current_hash: string;
  version_count: number;
  first_seen_at: string;
  last_checked_at: string;
}

export interface NoticeVersion {
  id: number;
  notice_id: number;
  version_no: number;
  content_hash: string;
  raw_snapshot_key: string;
  text: string;
  created_at: string;
}

export interface NoticeDetail {
  notice: Notice;
  versions: NoticeVersion[];
}

export interface Notification {
  /** The section it is of: "nitt" or "jobs". */
  source: string;
  id: string;
  title: string;
  detail: string;
  at: string;
  read: boolean;
}

export interface Notifications {
  items: Notification[];
  unread: number;
  missing: string[];
}

export interface User {
  id: number;
  email: string;
  profile: Record<string, unknown>;
  is_admin: boolean;
}

export interface SignedIn {
  token: string;
  user: User;
}
