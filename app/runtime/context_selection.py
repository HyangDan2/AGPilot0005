"""Deterministic budget competition between optional conversation turns."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from app.schemas.gateway import GatewayMessage
from app.workspace.textutil import evidence_coverage, evidence_terms
from app.runtime.conversation_archive import _sentences, is_critical


@dataclass(frozen=True)
class ContextSelection:
    messages: list[GatewayMessage]
    used_tokens: int
    mandatory_tokens: int
    dropped_turns: int


def select_context(messages: list[GatewayMessage], budget: int, count: Callable[[GatewayMessage], int],
                   strategy: str) -> ContextSelection:
    """Retain mandatory instructions and the active turn; treat older tool pairs atomically."""
    costs = [count(message) for message in messages]
    last_user = next((i for i in range(len(messages)-1,-1,-1) if messages[i].role=='user'),len(messages))
    mandatory = {i for i,m in enumerate(messages) if m.role=='system' or i>=last_user}
    if any(m.role == 'user' and any(is_critical(sentence) for sentence in _sentences(m.content or ''))
           for m in messages[:last_user]):
        # Let the existing context compactor carry source and revision state forward.
        total = sum(costs)
        return ContextSelection(messages, total, sum(costs[i] for i in mandatory), 0)
    must = sum(costs[i] for i in mandatory)
    total = sum(costs)
    if total<=budget or must>budget:
        # The existing compact/retry and Gateway rejection contracts handle mandatory overflow.
        return ContextSelection(messages,total,must,0)
    terms=evidence_terms(messages[last_user].content or '') if last_user<len(messages) else []
    turns=[]
    for i,m in enumerate(messages[:last_user]):
        if i in mandatory:
            continue
        if m.role=='user' or not turns:
            turns.append([])
        turns[-1].append(i)
    ranked=[]
    for index, turn in enumerate(turns):
        text=' '.join(messages[i].content or '' for i in turn if messages[i].role!='assistant')
        relevance=evidence_coverage(text,terms)
        recency=(index+1)/max(1,len(turns))
        evidence=any(messages[i].role=='tool' for i in turn)
        tokens=sum(costs[i] for i in turn)
        priority=0.45*recency+(0.18 if evidence else 0.0)
        utility=priority + 2.0*relevance
        score=priority if strategy=='priority' else utility if strategy=='relevance' else utility/(max(1,tokens)**0.65)
        ranked.append((score,index,tokens,turn))
    selected=set(mandatory)
    left=budget-must
    kept=0
    for _,_,tokens,turn in sorted(ranked,reverse=True):
        if tokens<=left:
            selected.update(turn)
            left-=tokens
            kept+=1
    return ContextSelection([m for i,m in enumerate(messages) if i in selected],budget-left,must,len(turns)-kept)
