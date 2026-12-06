"""New synthetic retrieval diagnostics; never a replacement for frozen qualification.

Reuses the production Workspace indexer/retriever and authenticated Gateway embeddings.
No user documents, original private dev/hold-out or blind questions are used.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from r34_baseline_local import workspace_env, pct


FACTS=[
 ('backup','Immutable backups are retained for 37 days.','How long are immutable backups retained?','변경 불가 백업의 보존 기간은?'),
 ('cancel','Cancellation stops the pending model request without repeating committed tool writes.','What happens to committed writes after cancellation?','취소할 때 이미 저장한 도구 작업을 다시 실행하나요?'),
 ('budget','The agent owns context selection; the gateway rejects inputs that exceed the configured token budget.','Who chooses which conversational context is retained?','대화 컨텍스트를 선택하는 책임은 누구에게 있나요?'),
 ('revision','A fact revision appends a new record and explicitly supersedes an older fact without deleting its history.','How is an obsolete fact replaced while preserving history?','이전 사실을 삭제하지 않고 수정하는 방법은?'),
 ('tenant','Workspace access is isolated by tenant, owner, service and branch.','Which boundaries isolate workspace access?','작업 공간의 접근 격리 기준은?'),
 ('commit','A verified candidate is committed atomically only when the original content hash still matches.','What condition prevents overwriting a concurrent user edit?','동시 사용자 편집을 덮어쓰지 않도록 어떤 조건을 검사하나요?'),
 ('stream','Content-first streaming presents provisional document text before artifact commit.','When can provisional document content first become visible?','파일 저장 전에 임시 문서 본문을 볼 수 있나요?'),
 ('embedding','The local embedding service returns 1024-dimensional semantic vectors through an authenticated gateway grant.','How many components does each semantic vector contain?','시맨틱 벡터의 차원 수는?'),
 ('timeout','Provider calls terminate after the configured deadline and release their concurrency reservation.','What resources are released when a provider deadline expires?','모델 호출의 제한 시간이 지나면 어떤 자원을 해제하나요?'),
 ('verify','When visual verification is required but unavailable, the artifact remains unverified and cannot be promoted as verified.','Can an artifact pass when required visual checks cannot run?','필수 시각 검증을 수행할 수 없으면 합격 처리하나요?'),
 ('cache','Unchanged memory revisions reuse parsed snapshots without mandatory additional language-model calls.','Does ordinary cached memory loading require another generation call?','캐시된 메모리를 읽을 때 언어 모델을 추가 호출하나요?'),
 ('hash','Prompt integrity is observed with a SHA-256 hash instead of logging private prompt bodies.','How can prompt integrity be monitored without storing prompt text?','프롬프트 원문을 저장하지 않고 무결성을 추적하는 방법은?'),
]

UNANSWERABLE = [
    "What is the backup encryption key rotation interval?",
    "What is the exact provider timeout in seconds?",
    "Who signs off on external tenant data transfers?",
    "What are the artifact revision retention limits?",
    "Which office building hosts the cafeteria?",
    "What is the code name of the unrelated logistics project?",
    "캔버스 초안의 최대 파일 크기는 얼마인가요?",
    "전시회 입장권 가격은 얼마인가요?",
]


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--desktop-state',type=Path,required=True)
    parser.add_argument('--state',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--gated',action='store_true',help='Use the expanded v2 development dataset and measure the production gate.')
    parser.add_argument('--trace',action='store_true',help='Export sanitized candidate rank/score traces for synthetic queries.')
    parser.add_argument('--validation',type=Path,help='Read a separately frozen synthetic validation fixture.')
    parser.add_argument('--adaptive',action='store_true',help='Enable the Adaptive Evidence Selection candidate.')
    parser.add_argument('--oracle-sample-out',type=Path,help='Export the frozen synthetic Wave 1 answer smoke sample.')
    args=parser.parse_args();args.state.mkdir(parents=True,exist_ok=True)
    if args.oracle_sample_out and not args.validation:
        parser.error('--oracle-sample-out requires the frozen synthetic validation fixture')
    os.environ.setdefault('AGCORE_STATE_DIR',str(args.state/'runtime'))
    os.environ.setdefault('AGCORE_RUNTIME_CONFIG_PATH',str(args.state/'runtime_config.json'))
    from app.workspace.contracts import WorkspaceWriteRequest
    from app.workspace import vector_index
    desktop=json.loads((args.desktop_state/'services.json').read_text())
    token=json.loads((args.desktop_state/'gateway'/'callers.json').read_text())['portable']
    env=workspace_env(args.state/'index',{
        'embedding_provider':'gateway','embedding_gateway_url':desktop['urls']['gateway'],
        'embedding_gateway_route':'portable','embedding_gateway_token':token,'embedding_dimension':1024,
        'embedding_capability_file':'','embedding_timeout_seconds':120,'search_max_top_k':200,
        'adaptive_evidence_enabled':args.adaptive})
    assert env.embedder.available and env.embedder.semantic,'Real semantic Gateway embedding required'
    identity='desktop-synthetic-rag-smoke-v2' if args.gated else 'desktop-synthetic-rag-smoke-v1'
    ws=env.manager.create_workspace(env.scope,identity).workspace_id
    documents=[];queries=[]
    for i,(topic,text,en,ko) in enumerate(FACTS):
        path=f'facts/{topic}.md';documents.append({'path':path,'text':f'# Current {topic} policy\n{text}\n'})
        for lang,q in [('en',en),('ko',ko)]:queries.append({'id':f'{topic}-{lang}','query':q,'gold_path':path,'gold_span':text})
        for n in range(8):
            # Near-topic documents do not contain the actual policy decision.
            documents.append({'path':f'distractors/{topic}-{n}.md','text':f'# Planning note {topic} {n}\nThe {topic} design is under review. No final parameter or approved policy has been recorded in this note. Contact the maintainer before changing {topic} behavior.\n'})
    dataset={'identity':identity,'documents':documents,'queries':queries}
    if args.gated:
        dataset['unanswerable'] = UNANSWERABLE
    if args.validation:
        if not args.gated:
            parser.error('--validation requires --gated')
        dataset=json.loads(args.validation.read_bytes())
        documents=dataset['documents']
        queries=[q for q in dataset['queries'] if q['answerable']]
        identity=dataset['identity']
    negatives=([q for q in dataset['queries'] if not q['answerable']] if args.validation else
               [{'id':f'unanswerable-{i}','query':query} for i,query in enumerate(UNANSWERABLE,1)])
    digest=hashlib.sha256(json.dumps(dataset,ensure_ascii=False,sort_keys=True,
                                     separators=(',',':') if args.validation else None).encode()).hexdigest()
    (args.state/'dataset.json').write_text(json.dumps(dataset,ensure_ascii=False,indent=2),encoding='utf-8')
    paths={};started=time.perf_counter()
    for doc in documents:
        written=env.manager.write_file(ws,env.scope,WorkspaceWriteRequest(path=doc['path'],content=doc['text']))
        paths[written.file.file_id]=doc['path']
    while env.indexer.run_pending(limit=50,workspace_id=ws):pass
    index_s=time.perf_counter()-started
    rows=env.store.load_vectors(ws,env.embedder.index_key)
    by_id={row['chunk_id']:row for row in rows}
    assert len(rows)>=len(documents),'Index coverage incomplete'
    def references(q):
        return q['evidence'] if 'evidence' in q else [{'path':q['gold_path'],'span':q['gold_span']}]

    def hit(ids,q):
        return all(any(paths[by_id[c]['file_id']]==ref['path'] and ref['span'] in by_id[c]['content'] for c in ids)
                   for ref in references(q))

    spans={q['id']:hit(by_id,q) for q in queries}
    entry=env.retriever.vector_cache.get(env.store,ws,env.embedder.index_key)
    metrics={};timings=[];rank_changes=0
    counts={name:{str(k):0 for k in (10,50,100,200)} for name in ('lexical','dense_product','float32_full','int8_raw','hybrid_rrf','candidate_union')}
    for q in queries:
        s=time.perf_counter()
        lexical=env.retriever.search_keyword(ws,q['query'],top_k=200)
        dense=env.retriever.search_vector(ws,q['query'],top_k=200)
        values=env.embedder.embed_query(q['query'])
        raw=[cid for cid,_ in vector_index.top_candidates(entry,values,set(paths),200)]
        exact=sorted(by_id,key=lambda cid:-(vector_index.exact_cosine(values,by_id[cid]['vector']) or -1))
        hybrid=env.retriever._rrf_fuse([lexical,dense],k=env.settings.search_rrf_k)
        lists={'lexical':[r.chunk_id for r in lexical],'dense_product':[r.chunk_id for r in dense],
               'float32_full':exact,'int8_raw':raw,'hybrid_rrf':[r.chunk_id for r in hybrid]}
        rank_changes+=int(exact[:10]!=raw[:10])
        for name,ids in lists.items():
            for k in (10,50,100,200):counts[name][str(k)]+=int(hit(ids[:k],q))
        for k in (10,50,100,200):
            union=list(dict.fromkeys(lists['lexical'][:k]+lists['dense_product'][:k]))
            counts['candidate_union'][str(k)]+=int(hit(union,q))
        timings.append((time.perf_counter()-s)*1000)
    for name,count in counts.items():metrics[name]={'hits':count,'denominator':len(queries),'recall':{k:round(n/len(queries),4) for k,n in count.items()}}
    report={'dataset_identity':dataset['identity'],'dataset_sha256':digest,'scope':'new_synthetic_development_smoke_only',
        'frozen_benchmark_used':False,'blind_used':False,'product_integration_qualified':False,
        'model':env.embedder.model_id,'dimensions':env.embedder.dimension,'documents':len(documents),'chunks':len(rows),
        'queries':len(queries),'span_coverage':sum(spans.values()),'index_seconds':round(index_s,2),
        'metrics':metrics,'queries_with_int8_top10_rank_change':rank_changes,'adaptive':args.adaptive,
        'combined_diagnostic_p50_ms':pct(timings,.5),'combined_diagnostic_p95_ms':pct(timings,.95),
        'answer_level':'BLOCKED_until_generation_contract_passes','alternative_embedding':'UNVERIFIED',
        'reference_reranker':'UNVERIFIED','resource_optimization':'no_product_change_selected'}
    if args.validation:
        report['scope']='independently_authored_synthetic_validation'
        report['dataset_file_sha256']=hashlib.sha256(args.validation.read_bytes()).hexdigest()
    if args.gated:
        from app.workspace.context import ContextAssembler

        assembler = ContextAssembler(env.store, env.settings, env.retriever)
        gated_rows = []
        oracle = []
        oracle_sample = {'v01', 'v05', 'v07', 'v11', 'v17', 'v18', 'v21', 'v24'}
        answerable_ids={q['id'] for q in queries}
        for q in queries + negatives:
            started = time.perf_counter()
            result = env.retriever.search(ws, q['query'], top_k=10)
            retrieval_ms = (time.perf_counter() - started) * 1000
            if result.degraded:
                raise RuntimeError(f"Gated retrieval degraded for {q['id']}")
            started = time.perf_counter()
            env.embedder.embed_query(q['query'])
            embedding_ms = (time.perf_counter() - started) * 1000
            context = assembler.build(ws, q['query'], top_k=10, token_budget=4096)
            ids = [item.chunk_id for item in result.results]
            answerable = q['id'] in answerable_ids
            if args.oracle_sample_out and q['id'] in oracle_sample:
                sources = [{'id': item.citation_id, 'path': paths[item.file_id], 'text': item.text,
                            'revision': item.revision} for item in context.excerpts]
                oracle.append({'id': q['id'], 'question': q['query'], 'evidence': sources,
                               'answer': q['gold_answer'], 'abstain': not answerable,
                               'citation_options': [[item['id'] for item in sources if item['path'] == ref['path']
                                                     and ref['span'] in item['text']] for ref in references(q)]})
            row={'id':q['id'],'answerable':answerable,'returned_count':len(ids),
                               'gold_span_hit':hit(ids,q) if answerable else None,
                               'assembled_context_tokens':context.used_tokens,
                               'retrieval_ms':round(retrieval_ms,2),'embedding_probe_ms':round(embedding_ms,2)}
            if args.trace:
                keyword=env.retriever.search_keyword(ws,q['query'],top_k=10)
                dense=env.retriever.search_vector(ws,q['query'],top_k=10)
                fused=env.retriever._suppress_adjacent(env.retriever._rrf_fuse([keyword,dense],k=env.settings.search_rrf_k),10)[:10]
                row['pre_gate_hit']=hit([item.chunk_id for item in fused],q) if answerable else None
                row['decision']=result.evidence
                row['candidates']=[{'rank':i,'path':paths[item.file_id],'lexical':item.keyword_score,
                                    'dense':item.vector_score,'fused':item.score,'coverage':item.term_coverage,
                                    'gold_ref':any(paths[item.file_id]==ref['path'] and ref['span'] in by_id[item.chunk_id]['content']
                                                   for ref in references(q)) if answerable else False}
                                   for i,item in enumerate(fused,1)]
            gated_rows.append(row)
        report['production_gate'] = {
            'gated_exact_span_hits_at_10':sum(row['gold_span_hit'] is True for row in gated_rows),
            'answerable':len(queries),'unanswerable':len(negatives),
            'unanswerable_with_no_results':sum(not row['answerable'] and row['returned_count']==0 for row in gated_rows),
            'answerable_with_no_results':sum(row['answerable'] and row['returned_count']==0 for row in gated_rows),
            'retrieval_p50_ms':pct([row['retrieval_ms'] for row in gated_rows],.5),
            'retrieval_p95_ms':pct([row['retrieval_ms'] for row in gated_rows],.95),
            'embedding_probe_p50_ms':pct([row['embedding_probe_ms'] for row in gated_rows],.5),
            'embedding_probe_p95_ms':pct([row['embedding_probe_ms'] for row in gated_rows],.95),
            'assembled_context_tokens_p50':pct([row['assembled_context_tokens'] for row in gated_rows],.5),
            'assembled_context_tokens_max':max(row['assembled_context_tokens'] for row in gated_rows),
            'rows':gated_rows,
        }
        if args.oracle_sample_out:
            assert {item['id'] for item in oracle} == oracle_sample
            args.oracle_sample_out.write_text(json.dumps({'dataset_sha256':digest,'cases':oracle},ensure_ascii=False,indent=2),encoding='utf-8')
    args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({'dataset':identity,'adaptive':args.adaptive,'out':str(args.out)},ensure_ascii=False),flush=True)


if __name__=='__main__':main()
