import json

import httpx
import pytest

from app.runtime.context import ContextManager
from app.runtime.context_selection import select_context
from app.runtime.conversation_archive import ConversationArchive
from app.runtime.grounded_synthesis import deduplicate_grounding, packet_for
from app.runtime.langgraph_r1 import LangGraphR1Runtime
from app.runtime.policy.constraints import ConstraintSpec
from app.runtime.recovery import recovery_suggestion
from app.runtime.semantic_memory import claim, commit, enqueue, identity_context, read_context, validated_records
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import GatewayMessage as Message


def result(mid, text, *, workspace='isolated', evidence=True):
    info = {'workspace_id':workspace,'context_text':text,'degraded':False,'no_search_results':not evidence,
            'excerpts':[{'citation_id':'cit_aa1','text':'The release is current.'}] if evidence else []}
    return Message(role='tool',name='workspace_retrieve',tool_call_id=mid,
                   content=json.dumps({'status':'ok','tool':'workspace_retrieve','result':info}))


def tool_call(mid):
    return Message(role='assistant',tool_calls=[{'id':mid,'function':{'name':'workspace_retrieve','arguments':'{}'}}])


def test_dedup_preserves_scoped_guard_and_leaves_other_scope_and_history_unchanged():
    context='<<<UNTRUSTED_DATA>>> The release is current. citation_id=cit_aa1'
    messages=[tool_call('older'),result('older',context),tool_call('other'),result('other',context,workspace='other'),
              Message(role='user',content='Which release is current?'),tool_call('latest'),result('latest',context)]
    output=deduplicate_grounding(messages,packet_for(messages,'',inspect_only=True))
    assert json.loads(output[1].content)['result']['context_text'] == ''
    assert output[3] == messages[3]
    assert json.loads(output[-1].content)['result']['context_text'] == context and output[-1].tool_call_id == 'latest'
    assert json.loads(messages[-1].content)['result']['context_text']==context


def test_utility_allocation_preserves_specific_evidence_at_same_pressure():
    manager=ContextManager()
    messages=[Message(role='system',content='Mandatory safety instruction.'),
              Message(role='user',content='The calibration reference for the north gauge is QV-71.'),
              Message(role='assistant',content='Acknowledged.'),
              Message(role='user',content='Unrelated operational filler. '*15),
              Message(role='assistant',content='Understood.'),
              Message(role='user',content='What calibration reference is assigned to the north gauge?')]
    selected=select_context(messages,120,manager.estimate_message_tokens,'utility')
    assert selected.used_tokens<=120 and selected.dropped_turns==1
    assert selected.messages[0]==messages[0] and selected.messages[-1]==messages[-1]
    assert messages[1] in selected.messages and messages[3] not in selected.messages


def _append(store,key,mid,text,prev):
    store.sync_turn(key,{'client_message_id':mid,'last_synced_message_id':prev},text)
    return mid


def _claim(text,value,existing='',operation='assert'):
    return {'entity':'release gate','attribute':'venue','value':value,'source_quote':text,
            'existing_id':existing,'kind':'decision','operation':operation}


def test_semantic_job_retains_scope_exact_source_and_recovers_a_stale_lease(monkeypatch,tmp_path):
    import app.runtime.semantic_memory as memory

    key=('t','o','s','conversation')
    monkeypatch.setenv('AGCORE_SEMANTIC_MEMORY_SCOPE','t|o|s')
    path=tmp_path/'archive.sqlite3'
    archive=ConversationArchive(path)
    first='We decided the release gate is Aspen Room.'
    second='We decided instead to use Maple Room for the release gate.'
    _append(archive,key,'m1',first,None)
    _append(archive,key,'m2',second,'m1')
    _append(archive,key,'m3','Where is the release gate?','m2')
    assert enqueue(archive,key,'main','workspace','m1')
    assert not enqueue(archive,key,'main','workspace','m1')
    assert enqueue(archive,key,'main','workspace','m2')
    assert not enqueue(archive,('t','another','s','conversation'),'main','workspace','m1')
    initial=claim(archive)
    assert initial and claim(archive) is None
    now=memory.time.time()
    monkeypatch.setattr(memory.time,'time',lambda:now+185)
    resumed=claim(ConversationArchive(path))
    assert resumed and resumed[7]!=initial[7]
    assert not commit(archive,initial,[_claim(first,'Aspen Room')])
    assert commit(archive,resumed,[_claim(first,'Aspen Room'),_claim('Forged sentence about West Room','West Room')])
    assert not read_context(archive,key,'main','workspace','m3','Where is the gate?')
    correction=claim(archive)
    prior=correction[-1][0]['fact_id']
    assert commit(archive,correction,[_claim(second,'Maple Room',prior,'revise')])
    current=read_context(archive,key,'main','workspace','m3','Where is the current gate?')
    assert 'Maple Room' in current and 'Aspen Room' not in current and 'West Room' not in current
    historical=read_context(archive,key,'main','workspace','m3','Where was the previous gate?')
    assert 'Aspen Room' in historical and '[superseded m1]' in historical
    assert not read_context(archive,key,'main','another','m3','Where is the current gate?')


def test_old_fact_is_retained_and_visible_for_identity_resolution():
    old_text = 'We decided the release gate is Aspen Room.'
    first = validated_records([], [_claim(old_text, 'Aspen Room', 'null')], old_text, 'old', 1)
    previous = first + [{**first[0], 'fact_id': f'other-{index}', 'source_revision': index + 2,
                         'entity': f'unrelated-{index}', 'attribute': 'contact', 'value': 'Sam'} for index in range(260)]
    assert len(validated_records(previous, [], 'Routine note.', 'last', 300)) == 261
    match = identity_context(previous, 'The release gate moved from Aspen Room to Juniper Hall.')
    assert len(match) == 40 and first[0]['fact_id'] in {record['fact_id'] for record in match}


def test_memory_cross_entity_revision_is_held_pending():
    old = 'We decided the release gate is Aspen Room.'
    new = 'The training gate was changed to Spruce Room.'
    existing = validated_records([], [_claim(old, 'Aspen Room')], old, 'first', 1)
    candidate = {**_claim(new, 'Spruce Room', existing[0]['fact_id'], 'revise'), 'entity': 'training gate'}
    records = validated_records(existing, [candidate], new, 'second', 2)
    assert [(row['status'], row['value']) for row in records] == [('active', 'Aspen Room'), ('pending', 'Spruce Room')]


def test_failed_revision_stays_hidden_and_respects_durable_cooldown(monkeypatch,tmp_path):
    from app.runtime import semantic_memory as memory

    key = ('t','o','s','conversation')
    monkeypatch.setenv('AGCORE_SEMANTIC_MEMORY_SCOPE','t|o|s')
    clock = [memory.time.time()]
    monkeypatch.setattr(memory.time, 'time', lambda: clock[0])
    archive = ConversationArchive(tmp_path/'archive.sqlite3')
    first = 'We decided the release gate is Aspen Room.'
    second = 'We decided the release gate is now Maple Room.'
    _append(archive,key,'m1',first,None)
    _append(archive,key,'m2',second,'m1')
    _append(archive,key,'m3','Where is the current gate?','m2')
    for mid in ('m1','m2'):
        assert enqueue(archive,key,'main','ws',mid)
    assert commit(archive,claim(archive),[_claim(first,'Aspen Room')])
    job = claim(archive)
    assert commit(archive,job,[],error='rate_limited',retry_after=memory.retry_deadline('8', now=clock[0]))
    reopened = ConversationArchive(archive.path)
    assert claim(reopened) is None
    assert not read_context(reopened,key,'main','ws','m3','Where is the current gate?')
    clock[0] += 9
    assert commit(reopened,claim(reopened),[],error='rate_limited',retry_after=clock[0]+8)
    clock[0] += 9
    assert claim(reopened) is None
    assert not read_context(reopened,key,'main','ws','m3','Where is the current gate?')


@pytest.mark.asyncio
@pytest.mark.parametrize('status', [401, 429, None])
async def test_real_qualification_never_returns_mock_on_http_or_transport_failure(monkeypatch,status):
    from app.config import settings
    from app.gateway.client import AIGatewayClient

    def fail(request):
        if status is None:
            raise httpx.ReadTimeout('timed out', request=request)
        return httpx.Response(status, json={'error': 'synthetic'}, headers={'Retry-After': '7'})

    monkeypatch.setattr(settings,'ALLOW_MOCK_FALLBACK',True)
    client = AIGatewayClient(base_url='http://mock-gw', route='test', require_real=True)
    monkeypatch.setattr(client,'_get_transport',lambda: httpx.MockTransport(fail))
    with pytest.raises(httpx.ReadTimeout if status is None else httpx.HTTPStatusError):
        await client.complete(messages=[Message(role='user',content='synthetic')])


@pytest.mark.asyncio
async def test_actual_graph_never_answers_with_a_system_abstention(monkeypatch):
    # WO-B01-S03 C-4 (PO decision) replaces the R34 behaviour this test used to pin: the ABSTAIN action
    # is never offered or executed, the model answers with its own words, and no abstention text appears.
    monkeypatch.setenv('AGCORE_ACTION_POLICY_ENABLED','true')
    calls=[]

    class Client:
        async def execute(self, **kwargs):
            calls.append(kwargs)
            return '문서에서 허가 위치를 찾지 못했습니다.', [], 'stop'

    state=AgentState(run_id='abstain',service_id='agcore-test',status='running',request_message='Where is the permit?',
                     custom_client=Client(),
                     messages=[Message(role='user',content='Where is the permit?'),tool_call('read'),result('read','',evidence=False)])
    constraints=ConstraintSpec(service_id='agcore-test',owner_id='qa',authenticated=True)
    trace=await LangGraphR1Runtime().execute(state,constraints)
    assert all(r['chosen_action']!='ABSTAIN' for r in trace['decision_records'])
    assert 'do not establish' not in (state.final_answer or '')
    assert len(calls)==1 and state.final_answer=='문서에서 허가 위치를 찾지 못했습니다.'


def test_recovery_suggests_a_read_only_followup_without_building_a_call():
    # WO-B01-S02 U2.6 PRE-GATE FIX-02: the follow-up is a suggestion for the model, never a system call
    bad=ToolExecutionTrace(step=1,tool_name='workspace_read_file',tool_call_id='x',
                           arguments={'workspace_id':'w','file_id':'f','mode':'indexed_chunks','cursor':'old'},
                           status='failed',error_code='index_not_ready')
    assert recovery_suggestion(bad)=={'tool':'workspace_read_file','change':'read the original with mode=auto'}
    assert recovery_suggestion(bad.model_copy(update={'error_code':'permission_denied'})) is None
