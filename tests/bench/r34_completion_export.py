"""Summarize existing portable qualification JSON into the Research-Hub import bundle."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from statistics import median


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--evidence',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--code-sha',required=True)
    args=parser.parse_args()
    sources={}

    def read(name):
        path=args.evidence/f'{name}.json'
        raw=path.read_bytes()
        sources[name]={'file':path.name,'sha256':hashlib.sha256(raw).hexdigest()}
        return json.loads(raw)

    def usage(attempts):
        attempts=list(attempts)
        return {key:sum((row.get('usage') or {}).get(key,0) for row in attempts)
                for key in ('prompt_tokens','completion_tokens','total_tokens')}

    def grounded(doc):
        rows=doc['rows']
        yes=[r for r in rows if r['answerable']]
        no=[r for r in rows if not r['answerable']]
        return {'grounded':[sum(r['pass'] for r in yes),len(yes)],
                'citation':[sum(r['citation_correct'] for r in yes),len(yes)],
                'no_answer':[sum(r['pass'] for r in no),len(no)],
                'calls':doc['provider_calls'],'latency_median_ms':median(r['wall_ms'] for r in rows),
                'provider_usage':usage(attempt for row in rows for attempt in row['attempts'])}

    def integrated(rows):
        return {'task_success':[sum(r['success'] for r in rows),len(rows)],
                'provider_usage':usage(attempt for row in rows for attempt in row['calls']),
                'latency_median_ms':median(r['wall_ms'] for r in rows),
                'model_calls':sum(len(r['calls']) for r in rows),
                'tool_executions':sum(len(r.get('tool_outcomes',[])) for r in rows)}

    matrix=read('r34-completion-actions-integrated')
    ablation=read('r34-completion-ablation')
    memory_original=read('r34-completion-memory')
    memory=read('r34-completion-memory-corrected')
    memory_extraction_original=read('r34-completion-memory-extraction')
    independent_memory=read('r34-completion-memory-independent')
    read('r34-completion-memory-independent-fixture')
    transport=read('r34-completion-transport')
    answer_docs={name:grounded(read(file)) for name,file in {
        'prior_baseline':'r34-completion-baseline','prior_dedup':'r34-completion-dedup',
        'prior_corrected':'r34-completion-final-grounded-frozen',
        'independent_baseline':'r34-completion-validation-base','independent_dedup':'r34-completion-validation-dedup',
        'independent_candidate':'r34-completion-validation-candidate',
        'confirmation_baseline':'r34-completion-confirmation-base',
        'confirmation_candidate':'r34-completion-confirmation-candidate',
        'targeted_regression':'r34-completion-final-retrieval-diagnostics',
    }.items()}
    grouped={}
    for row in [*matrix['rows'],*ablation['rows']]:
        grouped.setdefault(row['mode'],[]).append(row)
    result={'schema':'agcore.r34.research-qualification/1','code_sha':args.code_sha,'release_status':'HOLD',
            'datasets':{'integrated':matrix['dataset_sha256'],'semantic_memory':memory['dataset_sha256'],
                        'independent':'41629c494b12461f6c2942c8c8e642acecee361e0b0b321462b4e1502a05d708',
                        'confirmation':'b4c83b714ce1f62821b034531e6ea8c976351147d349d06c401994e68da89948',
                        'memory_identity_independent':independent_memory['dataset_sha256']},
            'grounding':answer_docs,'integrated':{mode:integrated(rows) for mode,rows in grouped.items()},
            'memory':{'foreground_calls':memory['foreground_calls'],'background_calls':memory['background_calls'],
                      'foreground_usage':usage(memory['rows']),'background_usage':usage(memory['background_jobs']),
                      'initial_extraction':memory_extraction_original['rows'],'development_retest_extraction':memory['extraction'],
                      'initial_background_usage':usage(memory_original['background_jobs']),
                      'independent_identity':{
                          'correct_cases':[sum(row['case_correct'] for row in independent_memory['rows']),len(independent_memory['rows'])],
                          'fact_states':[sum(row['facts_correct'] for row in independent_memory['rows']),
                                         sum(row['facts_expected'] for row in independent_memory['rows'])],
                          'background_calls':independent_memory['background_attempts'],
                          'usage':usage(job for row in independent_memory['rows'] for job in row['jobs'])},
                      'latency_median_ms':median(row['lag_ms'] for row in memory['background_jobs'] if row['lag_ms'] is not None),
                      'by_mode':{name:{probe:[sum(r['correct'] for r in rows),len(rows)]
                                      for probe in ('current','constraint','history')
                                      for rows in [[r for r in memory['rows'] if r['probe']==probe and r['candidate']==candidate]]}
                                 for name,candidate in (('baseline',False),('semantic_memory',True))}},
            'transport':{'controlled_egress_samples':len(transport['samples']),'message_sha256':transport['messages_sha256']},
            'blocked':{'pure_provider':'active BYOK credential is kept by Adapter','actual_fallback':'no secondary provider route',
                       'vision':'current provider image capability is false','full_promotion':'answer-quality and independent acceptance gates open'},
            'sources':sources}
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    main()
