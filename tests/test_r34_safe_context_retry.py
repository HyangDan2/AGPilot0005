"""Model-step retries preserve completed side effects and stop after consumption."""
import pytest

from app.gateway.client import GatewayContextExceeded, _raise_context_rejection
from app.runtime.graph import model_node
from app.runtime.state import AgentState
from app.schemas.gateway import GatewayMessage
import httpx


def rejected(dispatched=False):
    return GatewayContextExceeded({'provider_dispatched':dispatched,'max_input_tokens':8000})


@pytest.mark.asyncio
@pytest.mark.parametrize('failures',[1,2,3])
async def test_bounded_same_step_retry_preserves_completed_tool_state(failures):
    calls=[]
    class Client:
        async def execute(self,messages,**kwargs):
            calls.append(messages)
            if len(calls)<=failures:raise rejected()
            return 'done',[],'stop'
    messages=[GatewayMessage(role='system',content='CRITICAL_INSTRUCTION'),
              GatewayMessage(role='user',content='Current request'),
              GatewayMessage(role='assistant',tool_calls=[{'id':'write-1','function':{'name':'workspace_write_file','arguments':'{}'}}]),
              GatewayMessage(role='tool',tool_call_id='write-1',content='Already committed revision 2')]
    state=AgentState(run_id='retry',service_id='agcore-test',messages=messages,custom_client=Client(),tool_call_count=1,context_report={})
    if failures==3:
        with pytest.raises(GatewayContextExceeded):await model_node(state)
    else:
        await model_node(state)
    assert len(calls)==min(3,failures+1)
    assert state.step_count==1 and state.tool_call_count==1
    assert state.messages==messages
    assert all(any(m.role=='system' and m.content=='CRITICAL_INSTRUCTION' for m in call) for call in calls)
    assert all(any(m.role=='tool' and m.tool_call_id=='write-1' for m in call) for call in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize('dispatched,emit',[(True,False),(False,True)])
async def test_no_retry_after_dispatch_ambiguity_or_consumed_stream(dispatched,emit):
    calls=[];deltas=[]
    class Client:
        async def execute(self,messages,**kwargs):
            calls.append(1)
            if emit:await kwargs['on_content_delta']('already consumed')
            raise rejected(dispatched)
    async def delta(chunk):deltas.append(chunk)
    state=AgentState(run_id='retry',service_id='agcore-test',messages=[GatewayMessage(role='user',content='current')],custom_client=Client(),stream=True)
    with pytest.raises(GatewayContextExceeded):await model_node(state,on_delta=delta)
    assert len(calls)==1


def test_http_contract_is_typed_without_provider_text():
    r=httpx.Response(422,json={'error':{'code':'context_exceeded','provider_dispatched':False,'max_input_tokens':8000,'private':'never expose'}})
    with pytest.raises(GatewayContextExceeded) as caught:_raise_context_rejection(r)
    assert 'private' not in caught.value.details
    assert 'never expose' not in str(caught.value)


def test_long_history_compaction_uses_linear_token_estimation():
    from app.runtime.context import ContextManager
    class CountingContext(ContextManager):
        estimates=0
        def estimate_message_tokens(self,message,route=None):
            self.estimates+=1
            return super().estimate_message_tokens(message,route=route)
    cm=CountingContext()
    messages=[GatewayMessage(role='system',content='Critical system instruction')]
    for index in range(500):
        messages.extend([GatewayMessage(role='user',content=f'Request {index} '+'history '*100),
                         GatewayMessage(role='assistant',content='completed answer '*100)])
    messages.append(GatewayMessage(role='user',content='CURRENT_REQUEST_SENTINEL'))
    result,report=cm.compact_with_report(messages,budget_tokens=12000)
    assert result[0]==messages[0] and result[-1]==messages[-1]
    assert report.after_tokens<=12000
    # The old suffix rescans perform hundreds of thousands of estimates here.
    assert cm.estimates<12*len(messages)
