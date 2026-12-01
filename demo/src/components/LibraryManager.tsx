import { useCallback, useEffect, useMemo, useState } from 'react';
import { libraryApi, type LibraryItemDetail, type LibraryItemSummary, type ValidationReport } from '../api/library';

const KIND_LABELS: Record<string, string> = {
  skills: 'Skills', rules: 'Rules', hooks: 'Hooks', workflows: 'Workflows', tools: 'Tools', mcp: 'MCP',
};
const DRIFT_LABELS: Record<string, string> = {
  in_sync: 'Git과 일치',
  production_ahead_of_git: '운영 변경 (Git 반영 필요)',
  conflict_git_changed: '충돌: Git이 바뀜',
  disabled_in_production: '운영에서 비활성',
};
const STATUS_LABELS: Record<string, string> = {
  draft: '초안', pending_approval: '승인 대기', published: '게시됨', rejected: '반려', superseded: '대체됨', reverted: 'Git으로 복원',
};

/** WO-R33 WP-01: PO management of the AGCore Built-in Library (Git canonical, approved overlay). */
export function LibraryManager() {
  const [items, setItems] = useState<LibraryItemSummary[]>([]);
  const [manifestOk, setManifestOk] = useState(true);
  const [query, setQuery] = useState('');
  const [kind, setKind] = useState<string>('all');
  const [selected, setSelected] = useState<LibraryItemDetail | null>(null);
  const [fileName, setFileName] = useState('');
  const [draftFiles, setDraftFiles] = useState<Record<string, string>>({});
  const [note, setNote] = useState('');
  const [report, setReport] = useState<ValidationReport | null>(null);
  const [diffText, setDiffText] = useState('');
  const [message, setMessage] = useState<{ text: string; error?: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [drift, setDrift] = useState<{ in_sync: boolean; count: number } | null>(null);

  const refresh = useCallback(async () => {
    try {
      const [listed, driftReport] = await Promise.all([libraryApi.list(query), libraryApi.drift()]);
      setItems(listed.items);
      setManifestOk(listed.manifest.ok);
      setDrift({ in_sync: driftReport.in_sync, count: driftReport.items.length });
    } catch (error) {
      setDrift(null);
      setMessage({ text: (error as Error & { status?: number }).status === 401 || (error as Error & { status?: number }).status === 403
        ? '관리자 권한이 필요합니다(관리 콘솔 로그인 후 다시 여세요).' : (error as Error).message, error: true });
    }
  }, [query]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const open = async (item: LibraryItemSummary) => {
    const detail = await libraryApi.get(item.kind, item.id);
    setSelected(detail);
    setDraftFiles(detail.files);
    setFileName(Object.keys(detail.files)[0] ?? '');
    setReport(null);
    setDiffText('');
    setNote('');
  };

  const run = async (label: string, action: () => Promise<unknown>) => {
    setBusy(true);
    setMessage(null);
    try {
      await action();
      setMessage({ text: label });
      await refresh();
      if (selected) setSelected(await libraryApi.get(selected.kind, selected.id));
    } catch (error) {
      const failure = error as Error & { report?: ValidationReport };
      if (failure.report) setReport({ ...failure.report, ok: false });
      setMessage({ text: failure.message, error: true });
    } finally {
      setBusy(false);
    }
  };

  const shown = useMemo(() => items.filter((item) => kind === 'all' || item.kind === kind), [items, kind]);
  const dirty = selected ? JSON.stringify(draftFiles) !== JSON.stringify(selected.files) : false;

  const exportBundle = async () => {
    const bundle = await libraryApi.exportBundle();
    const blob = new Blob([JSON.stringify(bundle, null, 1)], { type: 'application/json' });
    const link = document.createElement('a');
    link.href = URL.createObjectURL(blob);
    link.download = `agcore-library-changes-${new Date().toISOString().slice(0, 10)}.json`;
    link.click();
    URL.revokeObjectURL(link.href);
  };

  const importBundle = async (file: File) => {
    const bundle = JSON.parse(await file.text());
    const result = await libraryApi.importBundle(bundle);
    setMessage({ text: `가져오기: 초안 ${result.created.length}개 생성, 실패 ${result.failed.length}개 (게시하려면 승인이 필요합니다)`,
      error: result.failed.length > 0 });
    await refresh();
  };

  return (
    <div className="console-card library-manager">
      <div className="card-title">Built-in Library</div>
      <p className="helper-text">
        Git의 <code>library/</code>가 기준입니다. 여기서의 변경은 운영 overlay에 리비전으로 저장되고, 승인해야 적용되며,
        Git과의 차이는 항상 아래에 표시됩니다(내보내기 후 커밋하세요).
      </p>
      <div className={`library-drift ${drift === null ? '' : drift.in_sync && manifestOk ? 'is-ok' : 'is-warn'}`} role="status">
        {drift === null ? 'Git 대비 상태를 확인하지 못했습니다.'
          : drift.in_sync && manifestOk ? 'Git과 운영 Library가 일치합니다.'
          : `Git과 다른 항목 ${drift.count}개${manifestOk ? '' : ' · manifest 체크섬 불일치'} — 내보내기로 Git에 반영하세요.`}
        <span className="library-drift-actions">
          <button type="button" className="btn-secondary" onClick={() => void exportBundle()}>변경 내보내기</button>
          <label className="btn-secondary library-import">
            가져오기(초안)
            <input type="file" accept="application/json" onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void importBundle(file);
              event.target.value = '';
            }} />
          </label>
        </span>
      </div>
      <div className="library-toolbar">
        <input className="form-input" placeholder="이름·내용 검색" value={query} onChange={(event) => setQuery(event.target.value)} />
        <select className="form-input" value={kind} onChange={(event) => setKind(event.target.value)} aria-label="종류">
          <option value="all">전체</option>
          {Object.entries(KIND_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </div>
      {message && <p className={message.error ? 'library-msg is-error' : 'library-msg'} role="status">{message.text}</p>}
      <div className="library-layout">
        <ul className="library-list" aria-label="Library 항목">
          {shown.map((item) => (
            <li key={`${item.kind}/${item.id}`}>
              <button type="button" className={selected?.id === item.id && selected.kind === item.kind ? 'is-active' : ''}
                onClick={() => void open(item)}>
                <span className="library-kind">{KIND_LABELS[item.kind]}</span>
                <strong>{item.id}</strong>
                <span className="library-sub">{item.summary}</span>
                <span className="library-tags">
                  {!item.enabled && <em>비활성</em>}
                  {item.protected && <em>보호됨</em>}
                  {item.source === 'overlay' && <em>운영 변경</em>}
                  {item.pending_approval.length > 0 && <em>승인 대기 {item.pending_approval.length}</em>}
                  {item.drift !== 'in_sync' && <em className="warn">{DRIFT_LABELS[item.drift] ?? item.drift}</em>}
                </span>
              </button>
            </li>
          ))}
        </ul>
        {selected ? (
          <section className="library-detail" aria-label={`${selected.kind}/${selected.id}`}>
            <header>
              <h3>{KIND_LABELS[selected.kind]} · {selected.id}</h3>
              <span className="library-sub">출처 {selected.source} · {DRIFT_LABELS[selected.drift] ?? selected.drift}
                {selected.published_revision ? ` · 게시 리비전 ${selected.published_revision}` : ''}</span>
            </header>
            <div className="library-files">
              {Object.keys(draftFiles).map((name) => (
                <button key={name} type="button" className={name === fileName ? 'is-active' : ''} onClick={() => setFileName(name)}>{name}</button>
              ))}
            </div>
            <textarea className="form-input mono library-editor" spellCheck={false} value={draftFiles[fileName] ?? ''}
              aria-label={`${fileName} 편집`}
              onChange={(event) => setDraftFiles({ ...draftFiles, [fileName]: event.target.value })} />
            <input className="form-input" placeholder="변경 메모 (리비전에 기록)" value={note} onChange={(event) => setNote(event.target.value)} />
            <div className="library-actions">
              <button type="button" className="btn-secondary" disabled={busy}
                onClick={() => void run('검증 완료', async () => setReport(await libraryApi.validate(selected.kind, selected.id, draftFiles)))}>검증</button>
              <button type="button" className="btn-primary" disabled={busy || !dirty}
                onClick={() => void run('초안 저장됨 — 제출 후 승인하면 적용됩니다',
                  () => libraryApi.saveDraft(selected.kind, selected.id, draftFiles, note, selected.checksum))}>초안 저장</button>
              <button type="button" className="btn-secondary" disabled={busy}
                onClick={() => void run('Git 대비 변경', async () => setDiffText((await libraryApi.diff(selected.kind, selected.id)).diff || '(차이 없음)'))}>Git과 비교</button>
              <button type="button" className="btn-secondary" disabled={busy || (selected.protected && selected.enabled)}
                title={selected.protected ? '보안·감사 훅이 있는 항목은 끌 수 없습니다' : ''}
                onClick={() => void run(selected.enabled ? '비활성화됨' : '활성화됨',
                  () => libraryApi.setEnabled(selected.kind, selected.id, !selected.enabled))}>{selected.enabled ? '비활성화' : '활성화'}</button>
              {selected.source === 'overlay' && (
                <button type="button" className="btn-secondary" disabled={busy}
                  onClick={() => void run('Git 버전으로 되돌림', () => libraryApi.revert(selected.kind, selected.id))}>Git으로 되돌리기</button>
              )}
            </div>
            {report && (
              <div className={`library-report ${report.ok ? 'is-ok' : 'is-error'}`} role="status">
                <strong>{report.ok ? '검증 통과' : '검증 실패'}</strong>
                {report.errors.map((error) => <div key={error}>✕ {error}</div>)}
                {report.warnings.map((warning) => <div key={warning}>! {warning}</div>)}
              </div>
            )}
            {diffText && <pre className="library-diff">{diffText}</pre>}
            <h4>리비전</h4>
            <table className="library-revisions">
              <thead><tr><th>#</th><th>상태</th><th>작성</th><th>메모</th><th /></tr></thead>
              <tbody>
                {[...selected.revisions].reverse().map((revision) => (
                  <tr key={revision.revision}>
                    <td>{revision.revision}</td>
                    <td>{STATUS_LABELS[revision.status] ?? revision.status}</td>
                    <td>{revision.author}{revision.approved_by ? ` → 승인 ${revision.approved_by}` : ''}</td>
                    <td>{revision.note}</td>
                    <td className="library-row-actions">
                      <button type="button" className="btn-secondary" disabled={busy}
                        onClick={() => void run(`리비전 ${revision.revision} 비교`, async () =>
                          setDiffText((await libraryApi.diff(selected.kind, selected.id, 'effective', String(revision.revision))).diff || '(차이 없음)'))}>비교</button>
                      {revision.status === 'draft' && (
                        <button type="button" className="btn-secondary" disabled={busy}
                          onClick={() => void run('승인 요청됨', () => libraryApi.transition(selected.kind, selected.id, revision.revision, 'submit'))}>제출</button>
                      )}
                      {revision.status === 'pending_approval' && (
                        <>
                          <button type="button" className="btn-primary" disabled={busy}
                            onClick={() => void run('승인됨 — 런타임에 적용했습니다', () => libraryApi.transition(selected.kind, selected.id, revision.revision, 'approve'))}>승인</button>
                          <button type="button" className="btn-secondary" disabled={busy}
                            onClick={() => void run('반려됨', () => libraryApi.transition(selected.kind, selected.id, revision.revision, 'reject'))}>반려</button>
                        </>
                      )}
                    </td>
                  </tr>
                ))}
                {!selected.revisions.length && <tr><td colSpan={5}>운영 리비전이 없습니다 (Git 버전 사용 중).</td></tr>}
              </tbody>
            </table>
          </section>
        ) : (
          <section className="library-detail library-empty">항목을 선택하세요.</section>
        )}
      </div>
    </div>
  );
}
