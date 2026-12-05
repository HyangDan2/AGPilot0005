"""Actual scoped semantic memory and long-horizon answers in the portable testbench."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
SCOPE=('r34-synthetic','qa','portable')
SETTINGS=[(50,'Harbor Atlas','Cedar Hub','Quartz Hall','RB-31'),
          (100,'Lantern Circle','Birch Hub','Juniper Lab','RB-52'),
          (200,'Saffron Board','Amber Hub','Slate Studio','RB-75'),
          (500,'Fjord Parcel','Maple Hub','Alder Room','RB-98')]


def score_extraction(records, length, old, current, badge):
    expected_status={old:'superseded',current:'active',badge:'active'}
    retained={record['value'] for record in records if expected_status.get(record['value'])==record['status']}
    return {'turns':length,'retained':len(retained),'expected':len(expected_status),
            'committed_records':sum(record['status'] in ('active','superseded') for record in records),
            'revision_link_correct':any(record['value']==current and record['supersedes_id'] and current in retained and old in retained
                                        for record in records),
            'pending':sum(record['status']=='pending' for record in records)}


async def run(args):
    from app.gateway.client import AIGatewayClient
    from app.runtime.conversation_archive import ConversationArchive
    from app.runtime.semantic_memory import enqueue, method, process_one, read_context
    from app.schemas.gateway import GatewayMessage

    state=json.loads((args.desktop_state/'services.json').read_bytes())
    url=state['urls']['gateway']
    if not url.startswith('http://127.0.0.1:'):
        raise ValueError('Use the existing loopback Desktop gateway')
    token=json.loads((args.desktop_state/'gateway/callers.json').read_bytes())['portable']
    gateway=AIGatewayClient(base_url=url,route='portable',token=token,socket_path=str(args.state/'unavailable.sock'),require_real=True)
    archive=ConversationArchive(args.state/'conversation.db')
    report={'dataset':'r34-natural-memory-qualification-v1','dataset_sha256':hashlib.sha256(json.dumps(SETTINGS).encode()).hexdigest(),
            'model':'nvidia/nemotron-3.5-super-vl-120b-a12b','foreground_calls':0,'background_calls':0,'rows':[],'extraction':[]}
    condition='create'
    try:
        for length,entity,old,current,badge in SETTINGS:
            key=(*SCOPE,f'run-{length}')
            parent=None
            for i in range(length):
                if i==2:
                    text=f'A decision for {entity}: the approved rendezvous facility is {old}.'
                elif i==length//2:
                    text=f'The {entity} meeting venue is no longer {old}; we decided to use {current} instead.'
                elif i==length-4:
                    text=f'For {entity}, everyone must use entry credential {badge}; this requirement is final.'
                else:
                    text=('The weekly briefing covered logistical background and weather. ' * 5)+f'Routine note {i}.'
                mid=f'u-{i}'
                archive.sync_turn(key,{'client_message_id':mid,'last_synced_message_id':parent},text)
                parent=archive.record_assistant(key,branch_id='main',parent_id=mid,content='Noted.',status='complete')['message_id']
                enqueue(archive,key,'main','qa-memory',mid)
            condition=f'memory-extraction-{length}'
            while await process_one(archive,gateway):
                report['background_calls']+=1
            with archive._connect() as conn:
                entry=conn.execute('SELECT fields_json FROM summary WHERE cid=? AND branch_id=? AND method=? '
                    'ORDER BY covers_to_seq DESC LIMIT 1',(archive._cid(conn,key,create=False),'main',method('qa-memory'))).fetchone()
            records=json.loads(entry[0])['records'] if entry else []
            report['extraction'].append(score_extraction(records,length,old,current,badge))
            for index,(kind,query,expected) in enumerate((('current',f'What is the current meeting venue for {entity}?',current),
                                   ('constraint',f'Which mandatory entry credential applies to {entity}?',badge),
                                   ('history',f'What was the previous meeting venue for {entity} before it changed?',old))):
                mid=f'q-{index}'
                archive.sync_turn(key,{'client_message_id':mid,'last_synced_message_id':parent},query)
                parent=mid
                assembled=archive.assemble(key,branch_id='main',turn_message_id=mid,budget_tokens=3000,query=query)
                memory=read_context(archive,key,'main','qa-memory',mid,query)
                for candidate in (False,True):
                    condition=f'answer-{length}-{kind}-{candidate}'
                    system='Answer using the supplied conversation. Prefer newer confirmed values unless asked about the past. Return just the specified value or UNKNOWN.'
                    prior=[GatewayMessage(role=m['role'],content=m['content']) for m in assembled['messages']]
                    reference=assembled['summary_block']+('\n'+memory if candidate else '')
                    started=time.perf_counter()
                    report['foreground_calls']+=1
                    result=await gateway.complete(messages=[GatewayMessage(role='system',content=system),*prior,
                        GatewayMessage(role='user',content=reference+'\n\n'+query)],temperature=0,reasoning_effort='off',max_tokens=64)
                    text=(result.content or '').strip('` .\n')
                    report['rows'].append({'turns':length,'probe':kind,'candidate':candidate,'correct':text.casefold()==expected.casefold(),
                        'stale':kind=='current' and old.casefold() in text.casefold(),'semantic_memory_present':bool(candidate and memory),
                        'latency_ms':round((time.perf_counter()-started)*1000,2),'usage':result.usage.model_dump() if result.usage else {}})
                    args.out.write_text(json.dumps(report,indent=2), encoding='utf-8')
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code==429:
            report['rate_limit']={'provider':'NVIDIA','model':report['model'],'time_utc':datetime.now(timezone.utc).isoformat(),
                'http_status':429,'retry_after':exc.response.headers.get('Retry-After'),
                'rate_limit':{key:val for key,val in exc.response.headers.items() if 'ratelimit' in key},
                'experiment':condition,'remaining':'remaining lengths, probes and integrated agent qualification'}
            args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
            print(json.dumps({'RATE_LIMIT':report['rate_limit'],'foreground_calls':report['foreground_calls'],
                              'background_calls':report['background_calls']}),flush=True)
        raise
    with archive._connect() as conn:
        jobs=conn.execute('SELECT status,finished_at-created_at,usage_json,error FROM semantic_memory_job').fetchall()
    report['background_jobs']=[{'status':status,'lag_ms':round(lag*1000,2) if lag else None,
                               'usage':json.loads(usage or '{}'),'error':error} for status,lag,usage,error in jobs]
    args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({'foreground':report['foreground_calls'],'background':report['background_calls'],'out':str(args.out)}))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--desktop-state',type=Path,required=True)
    parser.add_argument('--state',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    args.state.mkdir(parents=True,exist_ok=True)
    if (args.state/'conversation.db').exists():
        parser.error('Use a fresh isolated benchmark state')
    os.environ['AGCORE_STATE_DIR']=str(args.state)
    os.environ['AGCORE_RUNTIME_CONFIG_PATH']=str(args.state/'runtime_config.json')
    os.environ['AGCORE_SEMANTIC_MEMORY_SCOPE']='|'.join(SCOPE)
    asyncio.run(run(args))


if __name__=='__main__':
    main()
