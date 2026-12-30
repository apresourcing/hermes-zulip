"""Additional real-core regression checks for receiver-scoped identity."""
import asyncio
import json
from unittest.mock import patch

import pytest

from test_receiver_session_isolation import CORE, runtime, source_for
pytestmark = pytest.mark.skipif(not CORE, reason='Set HERMES_CORE_SOURCE for real-core integration')


@pytest.mark.parametrize('kind', ['group', 'dm'])
def test_missing_index_recovers_only_same_bot_history_after_restart(runtime, kind):
    adapter, store, db = runtime
    from gateway.session import SessionStore
    original = store.get_or_create_session(source_for(adapter(100), 'marketer', kind))
    db.append_message(original.session_id, 'user', 'Same receiver recovery fixture')
    foreign = store.get_or_create_session(source_for(adapter(101), 'research', kind))
    db.append_message(foreign.session_id, 'user', 'Different receiver recovery fixture')
    # Simulate lost routing entries after a restart while keeping durable rows.
    db.replace_gateway_routing_entries({}, scope=store._routing_scope())
    if store.sessions_dir.joinpath('sessions.json').exists():
        store.sessions_dir.joinpath('sessions.json').unlink()
    with patch('hermes_state.SessionDB', return_value=db):
        restarted = SessionStore(store.sessions_dir, store.config)
    recovered = restarted.get_or_create_session(source_for(adapter(100), 'marketer', kind))
    assert recovered.session_id == original.session_id
    assert recovered.session_id != foreign.session_id


@pytest.mark.parametrize('kind', ['group', 'dm'])
def test_scoped_identity_preserves_public_send_destination(runtime, kind):
    adapter, _, _ = runtime
    bot = adapter(100)
    source = source_for(bot, 'marketer', kind)
    sent = []

    class OfflineClient:
        async def post(self, url, **kwargs):
            sent.append(kwargs['data'])
            class Response:
                def raise_for_status(self):
                    pass
                def json(self):
                    return {'result': 'success', 'id': 321}
            return Response()

    bot._client = OfflineClient()
    result = asyncio.run(bot.send(source.chat_id, 'reply fixture', metadata={'thread_id': source.thread_id}))
    assert result.success
    assert json.loads(sent[0]['to']) == (42 if kind == 'group' else [7])
    if kind == 'group':
        assert sent[0]['topic'] == 'Shared topic'
    assert 'zulip-bot:' not in json.dumps(sent[0])


def test_isolation_fails_closed_before_bot_identity_is_verified(runtime):
    adapter, _, _ = runtime
    bot = adapter(100)
    bot.bot_user_id = None
    with pytest.raises(ValueError, match='verified Zulip bot user ID'):
        source_for(bot, 'marketer', 'group')


def test_disabled_isolation_retains_legacy_thread_identity(runtime):
    adapter, _, _ = runtime
    source = source_for(adapter(99, isolate=False), 'default', 'group')
    assert source.thread_id == 'Shared topic'
