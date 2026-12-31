"""Optional integration tests against an installed, unmodified Hermes core.

HERMES_CORE_SOURCE=/path/to/hermes-agent python -m pytest -q tests/integration
No network requests or live Hermes state are used.
"""
import importlib.util
import asyncio
import os
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

CORE = os.environ.get('HERMES_CORE_SOURCE')
pytestmark = pytest.mark.skipif(not CORE, reason='Set HERMES_CORE_SOURCE for real-core integration')


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    assert CORE is not None
    sys.path.insert(0, CORE)
    for key in list(os.environ):
        if key.startswith('ZULIP_'):
            monkeypatch.delenv(key)
    from gateway.config import GatewayConfig, PlatformConfig
    from gateway.platform_registry import PlatformEntry, platform_registry
    from gateway.session import SessionStore
    from hermes_state import SessionDB
    platform_registry.register(PlatformEntry(name='zulip', label='Zulip', adapter_factory=lambda cfg: None, check_fn=lambda: True))
    path = Path(os.environ.get('ZULIP_ADAPTER_SOURCE', str(Path(__file__).parents[2] / 'plugins/platforms/zulip/adapter.py')))
    spec = importlib.util.spec_from_file_location('isolated_real_zulip_adapter', path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = SessionDB(tmp_path / 'state.db')
    cfg = GatewayConfig(multiplex_profiles=True, sessions_dir=tmp_path / 'sessions')
    with patch('hermes_state.SessionDB', return_value=db):
        store = SessionStore(tmp_path / 'sessions', cfg)

    def adapter(bot_id, isolate=True):
        instance = module.ZulipAdapter(PlatformConfig(extra={
            'site_url': 'https://example.zulipchat.com',
            'bot_email': f'bot-{bot_id}@example.zulipchat.com',
            'api_key': 'offline-fixture-not-a-real-key',
            'isolate_bot_sessions': isolate,
        }))
        class OfflineIdentityClient:
            async def get(self, url):
                class Response:
                    def raise_for_status(self):
                        pass
                    def json(self):
                        return {'result': 'success', 'user_id': bot_id}
                return Response()
        instance._client = OfflineIdentityClient()
        asyncio.run(instance._load_bot_identity())
        instance._client = None
        return instance

    yield adapter, store, db
    db.close()
    sys.path.remove(CORE)


def source_for(adapter, profile, kind, topic='Shared topic'):
    message = {
        'id': 123, 'type': 'stream' if kind == 'group' else 'private',
        'sender_id': 7, 'sender_email': 'human@example.com', 'sender_full_name': 'Human',
        'stream_id': 42, 'display_recipient': 'Team', 'subject': topic,
    }
    event = adapter._build_message_event(message, 'hello', is_dm=kind == 'dm')
    event.source.profile = profile
    return event.source


@pytest.mark.parametrize('kind', ['group', 'dm'])
def test_different_receiving_bots_cannot_recover_each_others_transcripts(runtime, kind):
    adapter, store, db = runtime
    legacy = store.get_or_create_session(source_for(adapter(99, isolate=False), 'default', kind))
    db.append_message(legacy.session_id, 'user', 'Legacy default transcript fixture')
    # Keep the old unscoped Marketer entry in place: adoption must bypass it,
    # not delete or rewrite the shared/default history.
    old_marketer_entry = store.get_or_create_session(source_for(adapter(100, isolate=False), 'marketer', kind))
    marketer = store.get_or_create_session(source_for(adapter(100), 'marketer', kind))
    assert marketer.session_id != old_marketer_entry.session_id
    db.append_message(marketer.session_id, 'user', 'Marketer-only transcript fixture')
    research = store.get_or_create_session(source_for(adapter(101), 'research', kind))
    assert len({legacy.session_id, marketer.session_id, research.session_id}) == 3
