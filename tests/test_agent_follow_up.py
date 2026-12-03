from fake_llm import FakeClient, reply, resubmit
from test_agent_api import FIND_APPLE, REPORT, start, wait

from research_assistant.agents import saved


def script():
    return FakeClient(reply('Look up Apple.', provider='Plan host'), FIND_APPLE,
                      reply(tool_calls=[('submit_report', REPORT)], provider='Report host'), resubmit)


def test_follow_up_uses_the_original_cutoff_and_its_own_evidence(web):
    web.model = script()
    original = start(web, condition='B', preferences='Long horizon.')
    parent = wait(web, original)
    path = web.traces / f'{original}.jsonl'
    frozen = path.read_bytes()
    web.model = script()

    response = web.post(f'/api/agent-runs/{original}/follow-up', json={'question': 'What if margins fall?'})
    assert response.status_code == 202
    child_id = response.json()['run_id']
    assert child_id != original
    child = wait(web, child_id)
    assert child['status'] == 'finished'
    assert child['kind'] == 'follow-up' and child['parent_run_id'] == original
    assert child['question'] == 'What if margins fall?' and child['preferences'] == 'Long horizon.'
    assert child['cutoff'] == parent['cutoff'] and child['condition'] == parent['condition']
    assert path.read_bytes() == frozen
    events = saved.read_events(web.traces / f'{child_id}.jsonl')
    assert events[0]['historical'] is True
    assert any(e.get('name') == 'find_company' for e in events)
    brief = web.model.requests[0]['messages'][1]['content']
    assert f"Source report: {original}, evidence cutoff {parent['cutoff']}" in brief
    assert 'Apple Inc. files annual reports with the SEC.' in brief
    report = web.get(f'/api/agent-runs/{child_id}/report').json()
    assert f'- Follow-up to run {original}' in report['markdown']
    assert '<prior_report>' not in report['markdown']
    [root] = web.get('/api/agent-runs').json()['items']
    assert root['children'][0]['run_id'] == child_id


def test_follow_up_requires_a_finished_report_and_an_explicit_question(web):
    run_id = '20251105-090000-abc123'
    path = web.traces / f'{run_id}.jsonl'
    path.parent.mkdir(exist_ok=True)
    path.write_text('{"kind":"run_start","condition":"B (single agent)"}\n', encoding='utf-8')
    url = f'/api/agent-runs/{run_id}/follow-up'
    assert web.post(url, json={'question': 'What if margins fall?'}).status_code == 409
    assert web.post(url, json={'question': '  '}).status_code == 422
    assert web.post(url, json={'question': 'What if margins fall?', 'cutoff': '2026-01-01'}).status_code == 422
    assert web.model.requests == []


def test_a_saved_route_that_disappears_is_labelled_on_setup_and_the_report(web):
    (web.traces.parent / 'model_preferences.json').write_text(
        '{"agent_models":{"single_agent":"gone", "former_role":"gone"}}', encoding='utf-8')
    config = web.get('/api/config').json()
    assert config['default_agent_models'] == {}
    assert config['route_warnings'] == [
        'Ignored saved model source gone for single_agent because it is unavailable.',
        'Ignored saved model route for unknown role former_role.',
    ]
    web.model = script()
    run_id = start(web, condition='B')
    assert wait(web, run_id)['status'] == 'finished'
    report = web.get(f'/api/agent-runs/{run_id}/report').json()
    assert report['model'] == 'fake-model'
    assert report['route_warnings'] == config['route_warnings']
    assert {m['host']: m['calls'] for m in report['models']} == {'Plan host': 1, 'Report host': 1, None: 2}
    assert all(m['role'] == 'single_agent' and m['model'] == 'fake-model' for m in report['models'])
