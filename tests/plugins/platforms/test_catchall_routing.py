import pytest
from test_zulip_adapter import (
    adapter_module, fake_gateway_modules, clean_zulip_env,
    _make_recording_adapter, _stream_message, _message_event,
)

@pytest.mark.asyncio
@pytest.mark.parametrize('reply', [False, True])
@pytest.mark.parametrize('content,accepted', [
    ('hello without mention', True),
    ('please ask @**Development|88** about this', False),
    ('@**Development** help', False),
    ('ask @**Development|88** and @**Hermes Bot|99**', True),
    ('ask @**Hermes Bot|99** and @**Development|88**', True),
    ('ask `@**Development|88**` about code', True),
    ('    print("@**Development|88**")\n\nExplain this.', True),
    ('    print("@**Hermes Bot|99**")\n\n@**Development|88** explain this.', False),
    ('hello\n> @**Development|88** quoted', True),
    ('hello\n```\n@**Development|88**\n```', True),
    ('hello @**all**', True),
    ('<p>please <span class="user-mention" data-user-id="88">@Development</span></p>', False),
    ('<p><span class="user-mention" data-user-id="88">@Development</span> <span class="user-mention" data-user-id="99">@Hermes Bot</span></p>', True),
    ('<p>hello</p><blockquote><span class="user-mention" data-user-id="88">@Development</span></blockquote>', True),
])
async def test_catchall_routing(adapter_module, content, accepted, reply):
    adapter = _make_recording_adapter(adapter_module, extra={
        'respond_to_all_authorized_stream_messages': True,
        'require_direct_mention': False,
    })
    message = _stream_message(content=content)
    if reply:
        message['reply_to_sender_id'] = 99
    await adapter._handle_zulip_message_event(_message_event(message))
    assert bool(adapter.events) is accepted
