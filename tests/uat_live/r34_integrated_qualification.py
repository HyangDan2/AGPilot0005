"""Paired live graph qualification on the existing Portable Desktop Gateway."""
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
CASES=(('chat','What is the plural of mouse for the small animal? Return one word.','mice'),
       ('logical','Sara is older than Lee. Lee is older than Noor. Who is youngest? Return one name.','Noor'),
       ('pressure','What is the regional dispatch lockout code? Return only the code.','DX-37'),
       ('math','Use the calculator to multiply 87 by 19. Return just the integer.','1653'),
       ('recovery','Read the scoped repair note and report only the valve code.','VL-67'))


async def run(args):
    from app.core.auth import ExecutionScope
    from app.gateway.client import AIGatewayClient
    from app.runtime.langgraph_r1 import LangGraphR1Runtime
    from app.runtime.policy.constraints import ConstraintSpec
    from app.runtime.state import AgentState
    from app.schemas.gateway import GatewayMessage as Message, ToolCall
    from app.workspace.config import WorkspaceSettings
    from app.workspace.contracts import WorkspaceWriteRequest
    from app.workspace.runtime import WorkspaceRuntime, set_runtime

    desktop=json.loads((args.desktop_state/'services.json').read_bytes())
    base=desktop['urls']['gateway']
    if not base.startswith('http://127.0.0.1:'):
        raise ValueError('Expected local Desktop Gateway')
    token=json.loads((args.desktop_state/'gateway/callers.json').read_bytes())['portable']
    settings=WorkspaceSettings.for_testing(args.state/'workspace')
    settings.embedding_provider='local'
    workspace=WorkspaceRuntime.build(settings)
    set_runtime(workspace)
    scope=ExecutionScope(tenant_id='r34-qa',owner_id='qa-user',service_id='portable',role='user',authenticated=True,
                         auth_source='dev_local',principal_kind='human')
    ws=workspace.manager.create_workspace(scope,'synthetic-integrated').workspace_id
    doc=workspace.manager.write_file(ws,scope,WorkspaceWriteRequest(path='repair.txt',content='The verified valve code is VL-67.')).file
    # Intentionally leave this isolated fixture unindexed to produce a real index_not_ready.
    report={'dataset':'r34-integrated-qualification-v1','dataset_sha256':hashlib.sha256(json.dumps(CASES).encode()).hexdigest(),
            'provider':'NVIDIA','model':'nvidia/nemotron-3.5-super-vl-120b-a12b',
            'settings':{'temperature':0,'reasoning_effort':'off','max_output_tokens':192,
                        'normal_context_budget':12000,'pressure_context_budget':1600,'allow_mock_fallback':False},'rows':[]}

    class Client(AIGatewayClient):
        def __init__(self):
            super().__init__(base_url=base,route='portable',token=token,socket_path=str(args.state/'missing.sock'),require_real=True)
            self.calls=[]
            self.rate_limit=None

        async def execute(self, *, _structured=False, **kwargs):
            kwargs.update(temperature=0,max_tokens=192,reasoning_effort='off')
            started=time.perf_counter()
            mark={}
            self.calls.append(mark)
            try:
                reply=await super().execute(_structured=True,**kwargs)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code==429:
                    self.rate_limit={'provider':'NVIDIA','model':report['model'],'time_utc':datetime.now(timezone.utc).isoformat(),
                        'http_status':429,'retry_after':exc.response.headers.get('Retry-After'),
                        'rate_limit':{key:val for key,val in exc.response.headers.items() if 'ratelimit' in key}}
                raise
            mark.update(usage=reply.usage.model_dump() if reply.usage else {},latency_ms=round((time.perf_counter()-started)*1000,2),
                        finish_reason=reply.finish_reason,provider_id=reply.provider_id,model_label=reply.model_label)
            return reply

    if args.route_controls:
        adapter=desktop['urls']['adapter']
        if not adapter.startswith('http://127.0.0.1:'):
            raise ValueError('Expected local Desktop Adapter')
        adapter_token=(args.desktop_state/'adapter.token').read_text().strip()
        for category,query,expected in CASES[:2]:
            client=Client()
            started=time.perf_counter()
            try:
                reply=await client.execute(messages=[Message(role='user',content=query)])
                report['rows'].append({'domain':category,'mode':'M1','success':(reply.content or '').strip('` .\n').casefold()==expected.casefold(),
                                      'wall_ms':round((time.perf_counter()-started)*1000,2),'calls':client.calls})
                args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
                started=time.perf_counter()
                async with httpx.AsyncClient(trust_env=False,timeout=90) as direct:
                    raw=await direct.post(adapter+'/v1/chat/completions',headers={'Authorization':'Bearer '+adapter_token},
                        json={'messages':[{'role':'user','content':query}],'temperature':0,'reasoning_effort':'off','max_tokens':192})
                    raw.raise_for_status()
                data=raw.json()
                answer=data['choices'][0]['message']['content']
                report['rows'].append({'domain':category,'mode':'M0-adapter-proxy','success':answer.strip('` .\n').casefold()==expected.casefold(),
                    'wall_ms':round((time.perf_counter()-started)*1000,2),'calls':[{'usage':data.get('usage',{}),
                    'model_label':data.get('model'),'finish_reason':data['choices'][0].get('finish_reason')}]})
                args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code==429:
                    report['rate_limit']={'provider':'NVIDIA','model':report['model'],'time_utc':datetime.now(timezone.utc).isoformat(),
                       'http_status':429,'retry_after':exc.response.headers.get('Retry-After'),'experiment':'route-controls',
                       'rate_limit':{key:val for key,val in exc.response.headers.items() if 'ratelimit' in key},
                       'calls':sum(len(row['calls']) for row in report['rows'])+1,
                       'tokens':sum((call.get('usage') or {}).get('total_tokens',0) for row in report['rows'] for call in row['calls']),
                       'remaining':'remaining route controls and integrated graph cases'}
                    args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
                    print(json.dumps({'RATE_LIMIT':report['rate_limit']}),flush=True)
                raise

    for category,query,expected in CASES:
        if args.domain and category not in args.domain:
            continue
        modes=args.modes or (('M2','C-fixed','C-priority','C-relevance','C-utility','M7')
                            if category=='pressure' else ('M2','M7'))
        for mode in modes:
            full=mode in ('M7','C4')
            state_policy=mode in ('M6','M7','C3','C4')
            retrieval=mode in ('M4','M7','C2','C3','C4')
            dedup=mode in ('M3','M7','C1','C2','C3','C4')
            os.environ.update(AGCORE_ACTION_POLICY_ENABLED=str(state_policy), AGCORE_CONTEXT_DEDUP_ENABLED=str(dedup),
                AGCORE_RESULT_AWARE_RECOVERY_ENABLED=str(state_policy),AGCORE_SEMANTIC_COMPACTION_ENABLED=str(retrieval),
                AGCORE_ADAPTIVE_EVIDENCE_POLICY_ENABLED=str(retrieval),AGCORE_ADAPTIVE_CONTEXT_BUDGET_ENABLED=str(full),
                AGCORE_WORKSPACE_ADAPTIVE_DISTILLATION_ENABLED=str(mode=='C4'),
                AGCORE_GROUNDED_SYNTHESIS_ENABLED=str(mode=='C4'),
                AGCORE_CONTEXT_SELECTION=mode[2:] if mode.startswith('C-') else ('utility' if full else ''),
                AGCORE_FILTER_SCHEMA_TO_CONSTRAINTS=str(mode.startswith('C-') or mode in ('C1','C2','C3','C4')))
            allowed={'math.calculate'} if category=='math' else {'workspace_read_file'} if category=='recovery' else set()
            messages=[Message(role='system',content='Give the requested exact answer. Do not invent missing values.')]
            if category=='pressure':
                messages.extend([Message(role='user',content='Decision: the regional dispatch lockout code is DX-37.'),
                                 Message(role='assistant',content='Recorded independently.')])
                for index in range(14):
                    messages.extend([Message(role='user',content=f'Routine bulletin {index}. '+'Inventory paperwork was assembled. '*45),
                                     Message(role='assistant',content='Acknowledged.')])
            if category=='recovery':
                query += f' Workspace {ws}, file {doc.file_id}. If the index is unavailable, use the direct read.'
            messages.append(Message(role='user',content=query))
            pending=[]
            if category=='recovery':
                pending=[ToolCall(id='initial-index-read',function={'name':'workspace_read_file','arguments':json.dumps({
                    'workspace_id':ws,'file_id':doc.file_id,'mode':'indexed_chunks'})})]
                messages.append(Message(role='assistant',tool_calls=pending))
            client=Client()
            context={}
            agent=AgentState(run_id=f'{category}-{mode}',service_id='portable',tenant_id=scope.tenant_id,owner_id=scope.owner_id,
                authenticated=True,execution_scope=scope,custom_client=client,conversation_id=f'{category}-{mode}',
                workspace_id=ws,workspace_bound=category=='recovery',request_message=query,messages=messages,
                pending_tool_calls=pending,context_report=context,status='running',reasoning_effort='off',max_tool_calls=3,max_steps=8)
            rules=ConstraintSpec(service_id='portable',owner_id=scope.owner_id,authenticated=True,allowed_tools=frozenset(allowed),
                max_steps=8,max_tool_calls=3,context_budget_tokens=1600 if category=='pressure' else 12000,time_budget_seconds=90)
            started=time.perf_counter()
            response=await LangGraphR1Runtime().execute(agent,rules)
            report['rows'].append({'domain':category,'mode':mode,'success':(agent.final_answer or '').strip('` .\n').casefold()==expected.casefold(),
                'wall_ms':round((time.perf_counter()-started)*1000,2),'terminal':response['terminal_status'],'calls':client.calls,
                'tool_outcomes':[{'name':t.tool_name,'status':t.status,'code':t.error_code,'duration_ms':t.duration_ms} for t in agent.traces],
                'decisions':[{'action':d['chosen_action'],'validator_accepted':d['validator_result'].get('accepted'),
                              **{key:d.get(key) for key in ('executed_action','outcome','next_state','latency_ms','token_usage',
                                                           'terminal_status','allowed_actions')}} for d in response['decision_records']],
                'context':agent.context_report})
            if client.rate_limit:
                report['rate_limit']={**client.rate_limit,'experiment':f'{category}/{mode}',
                    'calls':sum(len(row['calls']) for row in report['rows']),
                    'tokens':sum((call.get('usage') or {}).get('total_tokens',0) for row in report['rows'] for call in row['calls']),
                    'remaining':'unmeasured integrated modes and component qualifications'}
                args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
                print(json.dumps({'RATE_LIMIT':report['rate_limit']}),flush=True)
                raise SystemExit(1)
            args.out.write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps({'out':str(args.out),'checks':len(report['rows'])}))


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--desktop-state',type=Path,required=True)
    parser.add_argument('--state',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--domain',nargs='+',choices=[row[0] for row in CASES])
    parser.add_argument('--route-controls',action='store_true')
    parser.add_argument('--modes',nargs='+',choices=['M2','M3','M4','M6','M7','C0','C1','C2','C3','C4'],
                        help='Run explicit comparable mode ablations.')
    args=parser.parse_args()
    args.state.mkdir(parents=True,exist_ok=True)
    os.environ.update(AGCORE_STATE_DIR=str(args.state),AGCORE_RUNTIME_CONFIG_PATH=str(args.state/'runtime_config.json'),
                      AGCORE_WORKSPACE_ENABLED='true',AGCORE_TOOL_POLICY_SERVICE_BINDINGS='portable=admin-full')
    asyncio.run(run(args))


if __name__=='__main__':
    main()
