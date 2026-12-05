"""Feedback persistence, ownership, CSRF and final-answer lifecycle."""
import asyncio
import json
import secrets

import main as main_mod
from conftest import login


def csrf(client):
    return {"X-Session-Id": client.cookies.get("motiv_session")}


def response(client, app, outcome="answered"):
    login(client)
    detail = client.post('/conversations', json={}, headers=csrf(client)).json()
    repo = app.state.conversations
    owner = asyncio.run(repo.db.query_one('SELECT owner_id FROM conversations WHERE id = ?', (detail['id'],)))
    response_id = secrets.token_hex(16)
    asyncio.run(repo.append_turn(owner['owner_id'], detail['id'], 'Question', 'Final answer',
                                response_id=response_id, outcome=outcome))
    url = f"/conversations/{detail['id']}/responses/{response_id}/feedback"
    return detail['id'], response_id, url


def test_rating_is_upserted_and_restored(client, app):
    cid, rid, url = response(client, app)
    assert client.post(url, json={'rating': 'like'}, headers=csrf(client)).status_code == 200
    changed = client.post(url, json={'rating': 'dislike', 'reason': 'unclear', 'comment': 'Too long'}, headers=csrf(client))
    assert changed.status_code == 200
    history = client.get(f'/conversations/{cid}').json()['messages'][-1]
    assert history['response_id'] == rid and history['feedback_eligible'] is True
    assert history['feedback'] == {'rating': 'dislike', 'reason': 'unclear', 'comment': 'Too long'}
    rows = asyncio.run(app.state.db.query('SELECT * FROM response_feedback'))
    assert len(rows) == 1
    client.post(url, json={'rating': 'like'}, headers=csrf(client))
    assert client.get(f'/conversations/{cid}').json()['messages'][-1]['feedback']['comment'] == ''


def test_foreign_answer_and_unknown_are_indistinguishable(client, app, client_factory):
    _, _, url = response(client, app)
    with client_factory() as other:
        login(other, '9000000001')
        a = other.post(url, json={'rating': 'like'}, headers=csrf(other))
        b = other.post('/conversations/missing/responses/missing/feedback', json={'rating': 'like'}, headers=csrf(other))
        assert a.status_code == b.status_code == 404
        assert a.json() == b.json()


def test_feedback_requires_csrf_and_session(client, app, client_factory):
    _, _, url = response(client, app)
    assert client.post(url, json={'rating': 'like'}).status_code == 403
    with client_factory() as other:
        assert other.post(url, json={'rating': 'like'}).status_code in {401, 403}


def test_only_completed_answers_can_be_rated(client, app):
    for outcome in ['needs_input', 'handoff', 'off_topic', 'boundary', 'error']:
        _, _, url = response(client, app, outcome)
        assert client.post(url, json={'rating': 'like'}, headers=csrf(client)).status_code == 409


def test_feedback_validation_and_secret_redaction(client, app):
    _, _, url = response(client, app)
    for payload in [{'rating': '5'}, {'rating': 'like', 'owner_id': 'other'},
                    {'rating': 'dislike', 'comment': 'x' * 2049}, {'rating': 'dislike', 'reason': 'anything'}]:
        assert client.post(url, json=payload, headers=csrf(client)).status_code == 422
    result = client.post(url, json={'rating': 'dislike', 'comment': 'Bearer secret-token-123'}, headers=csrf(client))
    assert result.status_code == 200
    assert 'secret-token-123' not in result.text


def test_tariff_card_includes_billing_fee():
    profile = {'billing': {'tariff': {'tariffPlan': {'name': 'Current tariff'}}},
               'roaming': {'tariff': {'constructor': {'abon': '313.25'}}}}
    rows = main_mod._profile_rows(profile, (main_mod.Intent.TARIFF_INFO,))
    assert rows[-1] == {'label': 'Абонплата', 'value': '313,25 ₽'}


def test_deleting_chat_cascades_to_feedback(client, app):
    cid, _, url = response(client, app)
    client.post(url, json={'rating': 'like'}, headers=csrf(client))
    assert client.delete(f'/conversations/{cid}', headers=csrf(client)).status_code == 200
    assert asyncio.run(app.state.db.query('SELECT * FROM response_feedback')) == []
    assert asyncio.run(app.state.db.query('SELECT * FROM response_turns')) == []


def test_completion_is_sent_only_after_persistence(client, app, monkeypatch):
    login(client)
    cid = client.post('/conversations', json={}, headers=csrf(client)).json()['id']

    async def handle(*args):
        yield {'type': 'status', 'label': 'Working'}
        yield {'type': 'card', 'title': 'Balance', 'rows': [{'label': 'Balance', 'value': '120 RUB'}]}
        yield {'type': 'message', 'text': 'Complete'}

    monkeypatch.setattr(main_mod, 'handle', handle)
    r = client.post('/chat', json={'message': 'Balance', 'conversation_id': cid}, headers=csrf(client))
    events = [json.loads(l[6:]) for l in r.text.splitlines() if l.startswith('data: ')]
    final = events[-1]
    assert final['type'] == 'completion' and final['feedback_eligible'] is True
    assert final['conversation_id'] == cid
    saved = client.get(f'/conversations/{cid}').json()['messages'][-1]
    assert saved['response_id'] == final['response_id']
    assert 'Balance' in saved['content'] and 'Complete' in saved['content']


def test_failed_stream_has_no_completion_or_rateable_answer(client, app, monkeypatch):
    login(client)
    cid = client.post('/conversations', json={}, headers=csrf(client)).json()['id']

    async def handle(*args):
        yield {'type': 'message', 'text': 'Partial'}
        raise RuntimeError('failed')

    monkeypatch.setattr(main_mod, 'handle', handle)
    r = client.post('/chat', json={'message': 'Question', 'conversation_id': cid}, headers=csrf(client))
    assert 'completion' not in r.text and '"type": "error"' in r.text
    assert len(client.get(f'/conversations/{cid}').json()['messages']) == 1
