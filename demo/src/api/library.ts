/**
 * WO-R33 WP-01: Built-in Library management API (PO, admin console).
 * Every change is a revision: save draft -> submit -> approve; Git stays canonical (drift/export).
 */

const IS_ADMIN_PROXY = typeof window !== 'undefined' && window.location.pathname.startsWith('/admin/agcore');
const BASE = IS_ADMIN_PROXY ? '/admin/agcore/api/v1/library' : '/api/v1/library';

export type LibraryKind = 'skills' | 'rules' | 'hooks' | 'workflows' | 'tools' | 'mcp';

export interface LibraryItemSummary {
  kind: LibraryKind;
  id: string;
  source: 'git' | 'overlay' | 'draft_only';
  enabled: boolean;
  protected: boolean;
  checksum: string | null;
  summary: string;
  pending_approval: number[];
  drift: string;
}

export interface LibraryRevision {
  revision: number;
  status: string;
  author: string;
  note: string;
  created_at: number;
  checksum: string;
  base_checksum: string | null;
  approved_by?: string;
}

export interface LibraryItemDetail extends LibraryItemSummary {
  files: Record<string, string>;
  git_checksum: string | null;
  published_revision: number | null;
  revisions: LibraryRevision[];
  info: Record<string, unknown>;
}

export interface ValidationReport {
  ok: boolean;
  errors: string[];
  warnings: string[];
  info: Record<string, unknown>;
}

async function csrf(): Promise<Record<string, string>> {
  if (!IS_ADMIN_PROXY) return {};
  try {
    const res = await fetch('/auth/session', { credentials: 'same-origin', cache: 'no-store' });
    if (!res.ok) return {};
    const session = (await res.json()) as { csrf?: string };
    return session.csrf ? { 'X-CSRF-Token': session.csrf } : {};
  } catch {
    return {};
  }
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const write = init.method && init.method !== 'GET';
  const headers: Record<string, string> = { ...(init.body ? { 'Content-Type': 'application/json' } : {}),
    ...(write ? await csrf() : {}) };
  const res = await fetch(`${BASE}${path}`, { credentials: 'same-origin', cache: 'no-store', ...init, headers });
  const text = await res.text();
  const data = text ? JSON.parse(text) : {};
  if (!res.ok) {
    const detail = data?.detail;
    const message = typeof detail === 'string' ? detail : detail?.message || `요청 실패 (${res.status})`;
    const error = new Error(message) as Error & { code?: string; status?: number; report?: unknown };
    error.code = detail?.code;
    error.status = res.status;
    error.report = detail?.context?.report;
    throw error;
  }
  return data as T;
}

export const libraryApi = {
  list: (query = '') => call<{ items: LibraryItemSummary[]; manifest: { ok: boolean; mismatched: string[]; library_version: string }; editable: boolean }>(
    `/items${query ? `?query=${encodeURIComponent(query)}` : ''}`),
  get: (kind: string, id: string) => call<LibraryItemDetail>(`/items/${kind}/${encodeURIComponent(id)}`),
  diff: (kind: string, id: string, base = 'git', target = 'effective') =>
    call<{ changed: boolean; diff: string }>(`/items/${kind}/${encodeURIComponent(id)}/diff?base=${base}&target=${target}`),
  validate: (kind: string, id: string, files: Record<string, string>) =>
    call<ValidationReport>('/validate', { method: 'POST', body: JSON.stringify({ kind, id, files }) }),
  saveDraft: (kind: string, id: string, files: Record<string, string>, note: string, expected_checksum: string | null) =>
    call<LibraryRevision>(`/items/${kind}/${encodeURIComponent(id)}/drafts`, {
      method: 'POST', body: JSON.stringify({ files, note, expected_checksum }) }),
  transition: (kind: string, id: string, revision: number, action: 'submit' | 'approve' | 'reject', reason = '') =>
    call<{ revision: LibraryRevision; runtime: Record<string, unknown> }>(
      `/items/${kind}/${encodeURIComponent(id)}/revisions/${revision}/${action}`,
      { method: 'POST', body: action === 'reject' ? JSON.stringify({ reason }) : undefined }),
  setEnabled: (kind: string, id: string, enabled: boolean) =>
    call<{ enabled: boolean; runtime: Record<string, unknown> }>(`/items/${kind}/${encodeURIComponent(id)}/enabled`, {
      method: 'POST', body: JSON.stringify({ enabled }) }),
  revert: (kind: string, id: string) => call(`/items/${kind}/${encodeURIComponent(id)}/revert`, { method: 'POST' }),
  drift: () => call<{ in_sync: boolean; items: LibraryItemSummary[]; manifest: { ok: boolean } }>('/drift'),
  exportBundle: (all = false) => call<Record<string, unknown>>(`/export${all ? '?all_items=true' : ''}`),
  importBundle: (bundle: unknown) => call<{ created: unknown[]; failed: { kind: string; id: string; code: string }[] }>(
    '/import', { method: 'POST', body: JSON.stringify(bundle) }),
  runtime: () => call<Record<string, unknown>>('/runtime'),
  handlers: () => call<{ handlers: { id: string; description: string }[] }>('/hook-handlers'),
};
