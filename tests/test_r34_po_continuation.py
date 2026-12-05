from dataclasses import replace
import json

import pytest

from app.runtime.conversation_archive import ConversationArchive
from app.runtime.graph import model_node
from app.runtime.policy.ag_policy import DefaultAGPolicy, EvidenceStrategy, StateView, evidence_strategy
from app.runtime.policy.constraints import ConstraintSpec
from app.runtime.policy.validator import ActionValidator
from app.runtime.recovery import result_class, screen
from app.runtime.state import AgentState
from app.schemas.agent import ToolExecutionTrace
from app.schemas.gateway import GatewayMessage, ToolCall


@pytest.mark.parametrize(('features', 'expected'), [
    ({}, EvidenceStrategy.DIRECT_ANSWER),
    ({'evidence_count':1}, EvidenceStrategy.MINIMAL_EVIDENCE),
    ({'recoverable_failure':True}, EvidenceStrategy.EXPANDED_EVIDENCE),
    ({'evidence_count':2,'document_count':2,'multipart':True}, EvidenceStrategy.MULTI_DOCUMENT),
    ({'evidence_count':1,'tentative':True}, EvidenceStrategy.GROUNDED_SYNTHESIS),
    ({'evidence_count':1,'protected_workflow':True}, EvidenceStrategy.SELECTIVE_VERIFICATION),
    ({'evidence_count':0,'retrieval_complete':True}, EvidenceStrategy.ABSTAIN),
    ({'evidence_count':0,'retrieval_complete':False}, EvidenceStrategy.EXPANDED_EVIDENCE),
])
def test_state_dependent_evidence_strategies(features, expected):
    assert evidence_strategy(features) is expected


def test_same_state_adapts_budget_and_validator_rejects_verification_downgrade(monkeypatch):
    state = StateView('r', 'agcore-test', 1, 1, 0, 30, 1900, False, extra_features={'evidence_count':1})
    constraints = ConstraintSpec(service_id='agcore-test', owner_id='qa', authenticated=True)
    policy = DefaultAGPolicy()
    monkeypatch.delenv('AGCORE_ADAPTIVE_EVIDENCE_POLICY_ENABLED', raising=False)
    assert policy.propose(state, constraints).proposed_parameters['context_budget_tokens'] == 12000
    monkeypatch.setenv('AGCORE_ADAPTIVE_EVIDENCE_POLICY_ENABLED', 'true')
    minimal = policy.propose(state, constraints)
    validator = ActionValidator()
    assert validator.validate(minimal, state, constraints).validated_action.parameters['context_budget_tokens'] == 4096
    audit = replace(state, extra_features={'verification_required':True,'evidence_count':1})
    rejected = validator.validate(minimal, audit, constraints)
    assert not rejected.accepted and rejected.fallback_action.parameters['evidence_strategy'] == EvidenceStrategy.SELECTIVE_VERIFICATION.value
    assert validator.validate(policy.propose(audit, constraints), audit, constraints).accepted


def _call(name, call_id, **args):
    return ToolCall(id=call_id, function={'name':name,'arguments':json.dumps(args)})


def _failed(name, code, **args):
    return ToolExecutionTrace(step=1, tool_name=name, tool_call_id='old', arguments=args, status='failed', error_code=code)


def test_recovery_allows_one_transient_read_and_never_replays_ambiguous_write(monkeypatch):
    read = _failed('workspace_read_file','tool_timeout',workspace_id='w',file_id='f')
    retry = _call('workspace_read_file','retry',workspace_id='w',file_id='f')
    duplicate = _call('workspace_read_file','duplicate',workspace_id='w',file_id='f')
    write = _failed('workspace_patch_file','tool_timeout',workspace_id='w',file_id='f',content='old')
    changed = _call('workspace_patch_file','changed',workspace_id='w',file_id='f',content='new')
    other = _call('workspace_patch_file','other',workspace_id='other',file_id='f',content='new')
    monkeypatch.delenv('AGCORE_RESULT_AWARE_RECOVERY_ENABLED', raising=False)
    assert screen([read], [retry])[0] == []
    monkeypatch.setenv('AGCORE_RESULT_AWARE_RECOVERY_ENABLED','true')
    execute, blocked = screen([read, write],[retry,duplicate,changed,other])
    assert [call.id for call in execute] == ['retry','other']
    assert [item['code'] for item in blocked] == ['repeated_failure','write_outcome_unconfirmed']
    assert result_class(None, '{"result":{"no_search_results":true}}') == 'insufficient_evidence'
    assert result_class('artifact_verification_required') == 'verification_failed'


def test_archive_natural_value_changes_are_scoped_and_rebuild_after_restart(monkeypatch, tmp_path):
    key = ('tenant','owner','service','thread')
    store = ConversationArchive(tmp_path / 'archive.sqlite3')
    turns = ['The loading gate is Gate North.', 'The loading gate moved from Gate North to Gate East.',
             'The loading gate moved from Gate South to Gate Red.', 'Which loading gate is current?']
    parent = None
    for i, content in enumerate(turns):
        mid = f'u{i}'
        store.sync_turn(key, {'client_message_id':mid,'last_synced_message_id':parent}, content)
        parent = store.record_assistant(key, branch_id='main', parent_id=mid, content='Acknowledged.',
                                        status='complete')['message_id']
    options = {'branch_id':'main','turn_message_id':'u3','budget_tokens':1500}
    monkeypatch.delenv('AGCORE_NATURAL_MEMORY_ENABLED', raising=False)
    before = store.assemble(key, **options)
    assert 'Gate North' in before['messages'][0]['content']
    monkeypatch.setenv('AGCORE_NATURAL_MEMORY_ENABLED','true')
    after = ConversationArchive(tmp_path / 'archive.sqlite3').assemble(key, **options)
    assert after['report']['natural_memory'] == {'active':1,'pending':1,'superseded':1,'conflict':0}
    assert 'Gate North' not in ' '.join(message['content'] for message in after['messages'])
    assert 'Gate Red' not in ' '.join(message['content'] for message in after['messages'])
    assert after['messages'][2]['content'] == 'The loading gate: Gate East'
    assert store.history(key)[0]['content'] == turns[0]
    assert ConversationArchive(tmp_path / 'archive.sqlite3').assemble(('tenant','other','service','thread'), **options)['messages'] == []
    historic = store.assemble(key, **options, query='What was the previous gate?')
    assert 'Gate North' in historic['messages'][0]['content']


@pytest.mark.asyncio
async def test_projected_answer_uses_one_call_and_preserves_verified_workflows():
    requests = []
    query = 'Which locker code is assigned?'
    citation = 'cit_a12b'
    source = 'The assigned locker code is RB-83.'
    call = _call('workspace_retrieve','search', query=query)
    messages = [GatewayMessage(role='user',content=query), GatewayMessage(role='assistant',tool_calls=[call]),
                GatewayMessage(role='tool',tool_call_id=call.id,content=json.dumps({'status':'ok',
                    'tool':'workspace_retrieve','result':{'context_text':f'{citation}\n{source}',
                    'excerpts':[{'citation_id':citation,'text':source}], 'retrieved':[{'excerpt':'redundant material'}]}}))]

    class Client:
        async def execute(self, **kwargs):
            requests.append(kwargs)
            return ('RB-83', [], 'stop')

    state = AgentState(run_id='a', service_id='agcore-test', custom_client=Client(), messages=messages, context_report={})
    await model_node(state, evidence_strategy_override=EvidenceStrategy.MINIMAL_EVIDENCE.value)
    assert len(requests) == 1
    projected = json.loads(requests[0]['messages'][-1].content)
    assert projected['status'] == 'ok' and projected['tool'] == 'workspace_retrieve'
    assert projected['result']['context_text'] == f'{citation}\n{source}'
    assert projected['result']['excerpts'] == [{'citation_id': citation, 'text': source}]
    assert projected['result']['retrieved'] == []
    assert requests[0]['tools'] is None
    assert 'response_format' not in requests[0] and state.context_report['evidence_strategy'][0]['execution'] == 'projected_context'
    state.content_first = {'path':'draft.docx'}
    await model_node(state, disable_tools=True, evidence_strategy_override=EvidenceStrategy.MINIMAL_EVIDENCE.value)
    assert 'redundant material' in requests[1]['messages'][-1].content
