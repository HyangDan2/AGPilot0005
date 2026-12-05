"""Paired planner-proposal probe using the existing AGCore Planner and Desktop route."""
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

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, os.environ.get('R34_PLANNER_EVALUATED_ROOT', str(ROOT)))
CORPUS = ROOT / 'tests/bench/fixtures/r34_semantic_planner_v1.json'
CAPS = {'search': 'workspace.rag.search', 'analyze': 'office.xlsx.analyze',
        'compare': 'office.docx.compare', 'deck': 'office.pptx.generate', 'write': 'workspace.file.write'}


def score(plan, case):
    steps = plan.steps if plan else ()
    actual = {step.capability for step in steps}
    sets = [{CAPS[key] for key in keys} for keys in [case['want'], *case.get('alternatives', [])]]
    expected = max(sets, key=lambda caps: len(caps & actual))
    # A transitive edge is sufficient. Ordering of independent siblings is irrelevant.
    parents = {}
    for step in plan.topological_order() if plan else ():
        parents[step.step_id] = set(step.depends_on).union(*(parents[parent] for parent in step.depends_on))
    by_id = {step.step_id: step.capability for step in steps}
    edges = {(by_id[parent], by_id[child]) for child, ancestor_ids in parents.items() for parent in ancestor_ids}
    dependencies = all((CAPS[left], CAPS[right]) in edges for left, right in case.get('edges', []))
    exact = actual in sets and len(steps) == len(actual)
    return {'pass': exact and dependencies, 'intent': bool(actual) == bool(expected),
            'precision': [len(actual & expected), len(actual)], 'coverage': [len(actual & expected), len(expected)],
            'dependencies': dependencies, 'capabilities': sorted(actual), 'steps': len(steps)}


async def run(args):
    from app.gateway.client import AIGatewayClient
    from app.workflow.planner import LLMPlannerAdapter, Planner, PlannerRequest, PlannerError

    desktop = args.desktop_state
    route = json.loads((desktop / 'services.json').read_bytes())['urls']['gateway']
    if not route.startswith('http://127.0.0.1:'):
        raise ValueError('Use the approved local Desktop Gateway')
    token = json.loads((desktop / 'gateway/callers.json').read_bytes())['portable']
    raw = CORPUS.read_bytes()
    data = json.loads(raw)
    cases = [(item, variant) for item in data['cases'] for variant in data['variants']
             if args.split == 'all' or data['split'][variant] == args.split]
    report = {'dataset': data['identity'], 'dataset_sha256': hashlib.sha256(raw).hexdigest(),
              'mode': args.mode, 'code_sha': args.code_sha, 'provider': 'NVIDIA',
              'model': 'nvidia/nemotron-3.5-super-vl-120b-a12b', 'split': args.split, 'rows': []}
    usage = []
    failed = None

    class Client(AIGatewayClient):
        async def complete(self, **kwargs):
            nonlocal failed
            item = {'requested_output_tokens': kwargs.get('max_tokens'), 'effort': kwargs.get('reasoning_effort')}
            usage.append(item)
            try:
                reply = await super().complete(**kwargs)
            except httpx.HTTPStatusError as exc:
                body = {}
                try:
                    body = exc.response.json()
                except ValueError:
                    pass
                if exc.response.status_code == 429 or isinstance(body, dict) and body.get('upstream_status') == 429:
                    failed = exc.response
                item['http_status'] = exc.response.status_code
                raise
            item.update(usage=reply.usage.model_dump() if reply.usage else {},
                        finish_reason=reply.finish_reason, model_label=reply.model_label,
                        provider_id=reply.provider_id, reasoning_characters=reply.reasoning_length)
            return reply

    gateway = Client(base_url=route, route='portable', token=token, require_real=True,
                     socket_path=str(args.state / 'not-used.sock'))
    from app.core.runtime_config import sync_route_contract
    limits = await gateway.get_route_limits()
    if limits and limits.get('context_tokens'):
        sync_route_contract('portable', limits)
    adapter = LLMPlannerAdapter(gateway, max_tokens=1600)
    planner = Planner(llm=None if args.mode == 'B0' else adapter)
    for case, variant in cases:
        usage.clear()
        ident = case['id'] + '-' + variant
        request = PlannerRequest(query=case['query'].format(variant=variant),
                                 available_capabilities=tuple(CAPS.values()),
                                 context={'workspace_id': 'ws_qa', 'reference_notes': f'The {variant} wording was supplied.'},
                                 budget={'reasoning_effort': args.effort} if args.mode == 'P2' else {})
        began = time.perf_counter()
        try:
            decision = await planner.aplan(request)
            row = {**score(decision.plan, case), 'route': decision.route, 'source': planner.last_plan_source}
        except PlannerError as exc:
            row = {**score(None, case), 'pass': False, 'intent': False, 'error': exc.code}
        report['rows'].append({'id': ident, 'domain': case['domain'], **row, 'calls': list(usage),
                               'planning_ms': round((time.perf_counter() - began) * 1000, 2)})
        if failed is not None:
            calls = [call for row in report['rows'] for call in row['calls']]
            report['rate_limit'] = {'provider': report['provider'], 'model': report['model'],
                'time_utc': datetime.now(timezone.utc).isoformat(), 'http_status': failed.status_code,
                'retry_after': failed.headers.get('Retry-After'), 'calls': len(calls),
                'tokens': sum(c.get('usage', {}).get('total_tokens', 0) for c in calls), 'experiment': args.mode,
                'remaining': len(cases) - len(report['rows'])}
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        if failed is not None:
            print(json.dumps({'RATE_LIMIT': report['rate_limit']}), flush=True)
            raise SystemExit(1)
    print(json.dumps({'mode': args.mode, 'rows': len(report['rows']), 'pass': sum(r['pass'] for r in report['rows'])}), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--desktop-state', type=Path, required=True)
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--code-sha', required=True)
    parser.add_argument('--mode', choices=('B0', 'B1', 'P2'), required=True)
    parser.add_argument('--split', choices=('all', 'development', 'validation'), default='all')
    parser.add_argument('--effort', default='off')
    args = parser.parse_args()
    args.state.mkdir(parents=True, exist_ok=True)
    os.environ.update(AGCORE_STATE_DIR=str(args.state.resolve()),
                      AGCORE_RUNTIME_CONFIG_PATH=str((args.state / 'runtime_config.json').resolve()),
                      AGCORE_R34_SEMANTIC_PLANNER=str(args.mode == 'P2'))
    asyncio.run(run(args))
