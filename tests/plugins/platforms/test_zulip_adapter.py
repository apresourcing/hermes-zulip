import asyncio
import hashlib
import importlib.util
import os
import stat
import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import pytest


ZULIP_ENV = {
    "ZULIP_SITE_URL",
    "ZULIP_BOT_EMAIL",
    "ZULIP_API_KEY",
    "ZULIP_ALLOWED_EMAILS",
    "ZULIP_ALLOWED_USER_IDS",
    "ZULIP_PEER_USER_IDS",
    "ZULIP_REQUIRE_DIRECT_MENTION",
    "ZULIP_ISOLATE_BOT_SESSIONS",
    "ZULIP_RESPOND_TO_ALL_AUTHORIZED_STREAM_MESSAGES",
    "ZULIP_BOT_FULL_NAME",
    "ZULIP_BOT_NAME",
    "ZULIP_DISPLAY_NAME",
    "ZULIP_ATTACHMENT_PUBLIC_BASE_URL",
    "ZULIP_ATTACHMENT_PUBLIC_DIR",
    "ZULIP_HOME_EMAIL",
    "ZULIP_HOME_USER_ID",
    "ZULIP_HOME_CHANNEL",
    "ZULIP_MAX_MESSAGE_CHARS",
    "ZULIP_ATTACHMENTS_ENABLED",
    "ZULIP_ATTACHMENT_MAX_BYTES",
    "ZULIP_ATTACHMENT_MAX_COUNT",
    "ZULIP_ATTACHMENT_ALLOWED_EXTS",
}


@dataclass
class FakePlatformConfig:
    extra: dict = field(default_factory=dict)


class FakePlatform:
    CUSTOM = "custom"


class FakeBasePlatformAdapter:
    def __init__(self, config):
        self.base_config = config


class FakeResponse:
    def __init__(
        self,
        payload=None,
        status_error=None,
        *,
        content=b"",
        headers=None,
        status_code=200,
    ):
        self.payload = payload
        self.status_error = status_error
        self.content = content
        self.headers = headers or {}
        self.status_code = status_code

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_error is not None:
            raise self.status_error


class FakeAsyncClient:
    instances = []

    def __init__(self, *, auth=None, post_responses=None, get_responses=None):
        self.auth = auth
        self.post_responses = list(post_responses or [])
        self.get_responses = list(get_responses or [])
        self.post_calls = []
        self.get_calls = []
        self.delete_calls = []
        self.closed = False
        FakeAsyncClient.instances.append(self)

    async def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if not self.post_responses:
            raise AssertionError("Unexpected POST")
        response = self.post_responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if not self.get_responses:
            raise AssertionError("Unexpected GET")
        response = self.get_responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def delete(self, url, **kwargs):
        self.delete_calls.append((url, kwargs))
        if not self.post_responses:
            raise AssertionError("Unexpected DELETE")
        response = self.post_responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    async def aclose(self):
        self.closed = True


@pytest.fixture(scope="session", autouse=True)
def fake_gateway_modules():
    gateway = types.ModuleType("gateway")
    gateway_config = types.ModuleType("gateway.config")
    gateway_platforms = types.ModuleType("gateway.platforms")
    gateway_platforms_base = types.ModuleType("gateway.platforms.base")

    gateway_config.Platform = FakePlatform
    gateway_config.PlatformConfig = FakePlatformConfig
    gateway_platforms_base.BasePlatformAdapter = FakeBasePlatformAdapter
    gateway_platforms_base.MessageEvent = object
    gateway_platforms_base.MessageType = object
    gateway_platforms_base.SendResult = object

    modules = {
        "gateway": gateway,
        "gateway.config": gateway_config,
        "gateway.platforms": gateway_platforms,
        "gateway.platforms.base": gateway_platforms_base,
    }
    previous = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    yield
    for name, module in previous.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


@pytest.fixture
def adapter_module(fake_gateway_modules):
    adapter_path = (
        Path(__file__).resolve().parents[3]
        / "plugins"
        / "platforms"
        / "zulip"
        / "adapter.py"
    )
    spec = importlib.util.spec_from_file_location("zulip_test_adapter", adapter_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def clean_zulip_env(monkeypatch):
    for env_name in ZULIP_ENV:
        monkeypatch.delenv(env_name, raising=False)


def _set_base_env(monkeypatch):
    monkeypatch.setenv("ZULIP_SITE_URL", "https://example.zulipchat.com/")
    monkeypatch.setenv("ZULIP_BOT_EMAIL", "bot@example.com")
    monkeypatch.setenv("ZULIP_API_KEY", "test-api-key")


def _patch_httpx_client(adapter_module, monkeypatch, *, post_responses=None, get_responses=None):
    FakeAsyncClient.instances = []

    def factory(**kwargs):
        return FakeAsyncClient(
            **kwargs,
            post_responses=post_responses,
            get_responses=get_responses,
        )

    monkeypatch.setattr(
        adapter_module,
        "httpx",
        types.SimpleNamespace(AsyncClient=factory, HTTPError=RuntimeError),
    )


def _make_adapter(adapter_module):
    return adapter_module.ZulipAdapter(
        FakePlatformConfig(
            extra={
                "site_url": "https://example.zulipchat.com/",
                "bot_email": "bot@example.com",
                "api_key": "test-api-key",  # pragma: allowlist secret
                "allowed_emails": ["alice@example.com"],
            }
        )
    )


def test_adapter_initialization_reads_env_before_config_extra(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_ALLOWED_EMAILS", "Alice@Example.com, bob@example.com")
    monkeypatch.setenv("ZULIP_ALLOWED_USER_IDS", " 123,456 ")
    monkeypatch.setenv("ZULIP_HOME_EMAIL", "Owner@Example.com")
    monkeypatch.setenv("ZULIP_MAX_MESSAGE_CHARS", "4096")

    config = FakePlatformConfig(
        extra={
            "site_url": "https://ignored.example.com",
            "bot_email": "ignored@example.com",
            "api_key": "ignored",  # pragma: allowlist secret
            "allowed_emails": ["ignored@example.com"],
            "allowed_user_ids": ["999"],
            "home_email": "ignored@example.com",
            "max_message_chars": 99,
        }
    )

    adapter = adapter_module.ZulipAdapter(config)

    assert adapter.site_url == "https://example.zulipchat.com"
    assert adapter.bot_email == "bot@example.com"
    assert adapter.api_key == "test-api-key"  # pragma: allowlist secret
    assert adapter.allowed_emails == {"alice@example.com", "bob@example.com"}
    assert adapter.allowed_user_ids == {"123", "456"}
    assert adapter.home_email == "Owner@Example.com"
    assert adapter.home_channel == {
        "chat_id": "dm_email:owner@example.com",
        "name": "Zulip Home",
    }
    assert adapter.max_message_chars == 4096


def test_adapter_initialization_uses_config_extra_as_fallback(adapter_module):
    config = FakePlatformConfig(
        extra={
            "site_url": "https://example.zulipchat.com/",
            "bot_email": "bot@example.com",
            "api_key": "test-api-key",  # pragma: allowlist secret
            "allowed_emails": ["Alice@Example.com"],
            "allowed_user_ids": ["123"],
            "home_user_id": "456",
            "max_message_chars": "2048",
        }
    )

    adapter = adapter_module.ZulipAdapter(config)

    assert adapter.site_url == "https://example.zulipchat.com"
    assert adapter.allowed_emails == {"alice@example.com"}
    assert adapter.allowed_user_ids == {"123"}
    assert adapter.home_user_id == "456"
    assert adapter.home_channel == {"chat_id": "dm_user:456", "name": "Zulip Home"}
    assert adapter.max_message_chars == 2048


def test_adapter_initialization_prefers_generic_home_channel(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_HOME_CHANNEL", "stream:12345:topic:Example%20topic")
    monkeypatch.setenv("ZULIP_HOME_EMAIL", "Owner@Example.com")

    adapter = adapter_module.ZulipAdapter(FakePlatformConfig())

    assert adapter.home_email == "Owner@Example.com"
    assert adapter.home_channel == {
        "chat_id": "stream:12345:topic:Example%20topic",
        "name": "Zulip Home",
    }


def test_check_requirements_false_without_base_credentials(adapter_module):
    assert adapter_module.check_requirements() is False


def test_check_requirements_true_with_base_credentials_and_httpx(
    adapter_module, monkeypatch
):
    _set_base_env(monkeypatch)
    monkeypatch.setattr(
        adapter_module.importlib.util,
        "find_spec",
        lambda name: object() if name == "httpx" else None,
    )

    assert adapter_module.check_requirements() is True


def test_check_requirements_false_when_httpx_missing(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setattr(adapter_module.importlib.util, "find_spec", lambda name: None)

    assert adapter_module.check_requirements() is False


def test_validate_config_accepts_credentials_and_ignores_missing_allowlist(
    adapter_module,
):
    config = FakePlatformConfig(
        extra={
            "site_url": "https://example.zulipchat.com/",
            "bot_email": "bot@example.com",
            "api_key": "test-api-key",  # pragma: allowlist secret
        }
    )

    assert adapter_module.validate_config(config) is True


def test_validate_config_rejects_missing_base_credential(adapter_module):
    config = FakePlatformConfig(
        extra={
            "site_url": "https://example.zulipchat.com",
            "bot_email": "bot@example.com",
        }
    )

    assert adapter_module.validate_config(config) is False


def test_env_enablement_returns_none_without_base_credentials(adapter_module):
    assert adapter_module._env_enablement() is None


def test_env_enablement_seeds_extras_and_email_home_channel(
    adapter_module, monkeypatch
):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_ALLOWED_EMAILS", "Alice@Example.com,bob@example.com")
    monkeypatch.setenv("ZULIP_ALLOWED_USER_IDS", "123, 456")
    monkeypatch.setenv("ZULIP_HOME_EMAIL", "Owner@Example.com")
    monkeypatch.setenv("ZULIP_MAX_MESSAGE_CHARS", "4096")

    extras = adapter_module._env_enablement()

    assert extras == {
        "site_url": "https://example.zulipchat.com",
        "bot_email": "bot@example.com",
        "api_key": "test-api-key",  # pragma: allowlist secret
        "allowed_emails": ["alice@example.com", "bob@example.com"],
        "allowed_user_ids": ["123", "456"],
        "max_message_chars": 4096,
        "home_channel": {
            "chat_id": "dm_email:owner@example.com",
            "name": "Zulip Home",
        },
    }


def test_env_enablement_seeds_user_id_home_channel(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_HOME_USER_ID", "12345")
    monkeypatch.setenv("ZULIP_MAX_MESSAGE_CHARS", "not-an-int")

    extras = adapter_module._env_enablement()

    assert extras["home_channel"] == {
        "chat_id": "dm_user:12345",
        "name": "Zulip Home",
    }
    assert "max_message_chars" not in extras


def test_env_enablement_seeds_generic_home_channel(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_HOME_CHANNEL", "stream:12345:topic:Example%20topic")

    extras = adapter_module._env_enablement()

    assert extras["home_channel"] == {
        "chat_id": "stream:12345:topic:Example%20topic",
        "name": "Zulip Home",
    }


def test_register_calls_register_platform_with_zulip_hooks(adapter_module):
    class FakeRegistryContext:
        def __init__(self):
            self.calls = []

        def register_platform(self, **kwargs):
            self.calls.append(kwargs)

    ctx = FakeRegistryContext()

    adapter_module.register(ctx)

    assert len(ctx.calls) == 1
    registration = ctx.calls[0]
    assert registration["name"] == "zulip"
    assert registration["label"] == "Zulip"
    assert registration["adapter_factory"](FakePlatformConfig()).__class__ is (
        adapter_module.ZulipAdapter
    )
    assert registration["check_fn"] is adapter_module.check_requirements
    assert registration["validate_config"] is adapter_module.validate_config
    assert registration["required_env"] == [
        "ZULIP_SITE_URL",
        "ZULIP_BOT_EMAIL",
        "ZULIP_API_KEY",
    ]
    assert registration["env_enablement_fn"] is adapter_module._env_enablement
    assert registration["cron_deliver_env_var"] == "ZULIP_HOME_CHANNEL"
    assert registration["allowed_users_env"] == "ZULIP_ALLOWED_USER_IDS"
    assert registration["max_message_length"] == 8000
    assert "Zulip supports Markdown" in registration["platform_hint"]
    assert registration["emoji"]
    assert registration["standalone_sender_fn"] is adapter_module._standalone_send


@pytest.mark.asyncio
async def test_send_exec_approval_posts_reaction_prompt_without_bot_reactions(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success", "id": 2001}),
        ]
    )

    result = await adapter.send_exec_approval(
        chat_id="stream:42:topic:release%20plan",
        command="rm -rf /tmp/example",
        session_key="zulip:session:1",
        description="dangerous command",
        metadata={"zulip_stream_id": 42, "zulip_topic": "release plan"},
    )

    assert result.success is True
    assert result.message_id == 2001
    message_call = adapter._client.post_calls[0]
    assert message_call[0] == "https://example.zulipchat.com/api/v1/messages"
    content = message_call[1]["data"]["content"]
    assert "👍 approve once" in content
    assert "♾️ approve all" in content
    assert "👎 reject" in content
    assert "rm -rf /tmp/example" in content
    assert adapter._approval_reactions["2001"] == {"session_key": "zulip:session:1"}
    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("emoji_name", "choice", "resolve_all"),
    [
        ("thumbs_up", "once", False),
        ("thumbs_down", "deny", False),
        ("infinity", "once", True),
    ],
)
async def test_reaction_event_resolves_pending_exec_approval(
    adapter_module,
    monkeypatch,
    emoji_name,
    choice,
    resolve_all,
):
    adapter = _make_recording_adapter(
        adapter_module,
        extra={"allowed_emails": [], "allowed_user_ids": ["123"]},
    )
    adapter._approval_reactions["2001"] = {"session_key": "zulip:session:1"}
    calls = []

    approval_module = types.ModuleType("tools.approval")
    approval_module.resolve_gateway_approval = lambda session_key, picked, resolve_all=False: calls.append(
        (session_key, picked, resolve_all)
    ) or 1
    tools_module = types.ModuleType("tools")
    monkeypatch.setitem(sys.modules, "tools", tools_module)
    monkeypatch.setitem(sys.modules, "tools.approval", approval_module)

    await adapter._handle_zulip_reaction_event(
        {
            "id": 42,
            "type": "reaction",
            "op": "add",
            "message_id": 2001,
            "user_id": 123,
            "emoji_name": emoji_name,
        }
    )

    assert calls == [("zulip:session:1", choice, resolve_all)]
    assert "2001" not in adapter._approval_reactions


@pytest.mark.asyncio
async def test_reaction_event_ignores_unauthorized_or_unknown_reactions(adapter_module, monkeypatch):
    adapter = _make_recording_adapter(
        adapter_module,
        extra={"allowed_emails": [], "allowed_user_ids": ["123"]},
    )
    adapter._approval_reactions["2001"] = {"session_key": "zulip:session:1"}
    calls = []
    approval_module = types.ModuleType("tools.approval")
    approval_module.resolve_gateway_approval = lambda *args, **kwargs: calls.append((args, kwargs)) or 1
    monkeypatch.setitem(sys.modules, "tools.approval", approval_module)

    await adapter._handle_zulip_reaction_event(
        {"type": "reaction", "op": "add", "message_id": 2001, "user_id": 666, "emoji_name": "thumbs_up"}
    )
    await adapter._handle_zulip_reaction_event(
        {"type": "reaction", "op": "add", "message_id": 2001, "user_id": 123, "emoji_name": "octopus"}
    )
    await adapter._handle_zulip_reaction_event(
        {"type": "reaction", "op": "remove", "message_id": 2001, "user_id": 123, "emoji_name": "thumbs_up"}
    )

    assert calls == []
    assert adapter._approval_reactions["2001"] == {"session_key": "zulip:session:1"}


@pytest.mark.asyncio
async def test_connect_registers_queue_stores_state_and_marks_connected(
    adapter_module, monkeypatch
):
    register_response = FakeResponse(
        {
            "result": "success",
            "queue_id": "queue-1",
            "last_event_id": 41,
            "event_queue_longpoll_timeout_seconds": 30,
            "max_message_length": 12000,
            "user_id": 99,
            "full_name": "Hermes Bot",
        }
    )
    _patch_httpx_client(adapter_module, monkeypatch, post_responses=[register_response])
    adapter = _make_adapter(adapter_module)
    marks = []
    adapter._mark_connected = lambda: marks.append("connected")

    async def idle_poll_loop():
        await asyncio.Event().wait()

    adapter._poll_loop = idle_poll_loop

    assert await adapter.connect(is_reconnect=True) is True

    client = FakeAsyncClient.instances[0]
    assert client.auth == ("bot@example.com", "test-api-key")
    assert client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/register",
            {"data": {"event_types": '["message", "reaction"]', "apply_markdown": "false"}},
        )
    ]
    assert adapter.queue_id == "queue-1"
    assert adapter.last_event_id == 41
    assert adapter.event_queue_longpoll_timeout_seconds == 30
    assert adapter.max_message_length == 12000
    assert adapter.max_message_chars == 12000
    assert adapter.bot_user_id == "99"
    assert adapter.bot_full_name == "Hermes Bot"
    assert adapter._poll_task is not None
    assert marks == ["connected"]

    await adapter.disconnect()


@pytest.mark.asyncio
async def test_connect_registration_failure_returns_false_without_marking_connected(
    adapter_module, monkeypatch
):
    register_response = FakeResponse({"result": "error", "code": "BAD_AUTH", "msg": "no"})
    _patch_httpx_client(adapter_module, monkeypatch, post_responses=[register_response])
    adapter = _make_adapter(adapter_module)
    marks = []
    adapter._mark_connected = lambda: marks.append("connected")

    assert await adapter.connect() is False

    assert marks == []
    assert FakeAsyncClient.instances[0].closed is True
    assert adapter._poll_task is None


@pytest.mark.asyncio
async def test_poll_once_ignores_non_message_events_and_advances_last_event_id(
    adapter_module,
):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        get_responses=[
            FakeResponse(
                {
                    "result": "success",
                    "events": [
                        {"id": 42, "type": "heartbeat"},
                        {"id": 43, "type": "message", "message": {"id": 100}},
                        {"id": 44, "type": "reaction", "op": "add", "message_id": 999, "emoji_name": "thumbs_up", "user_id": 123},
                    ],
                }
            )
        ]
    )
    adapter.queue_id = "queue-1"
    adapter.last_event_id = 41
    handled = []

    async def record_message_event(event):
        handled.append(event)

    adapter._handle_zulip_message_event = record_message_event
    reactions = []

    async def record_reaction_event(event):
        reactions.append(event)

    adapter._handle_zulip_reaction_event = record_reaction_event

    await adapter._poll_once()

    assert handled == [{"id": 43, "type": "message", "message": {"id": 100}}]
    assert reactions == [{"id": 44, "type": "reaction", "op": "add", "message_id": 999, "emoji_name": "thumbs_up", "user_id": 123}]
    assert adapter.last_event_id == 44
    assert adapter._client.get_calls == [
        (
            "https://example.zulipchat.com/api/v1/events",
            {
                "params": {"queue_id": "queue-1", "last_event_id": 41},
                "timeout": adapter.event_queue_longpoll_timeout_seconds + 10,
            },
        )
    ]


@pytest.mark.asyncio
async def test_poll_once_reregisters_on_bad_event_queue_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse(
                {
                    "result": "success",
                    "queue_id": "queue-2",
                    "last_event_id": 500,
                }
            )
        ],
        get_responses=[
            FakeResponse(
                {
                    "result": "error",
                    "code": "BAD_EVENT_QUEUE_ID",
                    "msg": "expired",
                }
            )
        ],
    )
    adapter.queue_id = "queue-1"
    adapter.last_event_id = 41

    await adapter._poll_once()

    assert adapter.queue_id == "queue-2"
    assert adapter.last_event_id == 500
    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
async def test_poll_retries_identity_before_reading_refreshed_queue(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"isolate_bot_sessions": True})
    adapter.queue_id = "expired"
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success", "queue_id": "fresh", "last_event_id": 500})
        ],
        get_responses=[
            FakeResponse({"result": "success", "user_id": 99}),
            FakeResponse({"result": "error", "code": "BAD_EVENT_QUEUE_ID"}),
            RuntimeError("temporary outage"),
            RuntimeError("still unavailable"),
            FakeResponse({"result": "success", "user_id": 99}),
            FakeResponse({"result": "success", "events": [_message_event(_base_message())]}),
        ],
    )

    await adapter._load_bot_identity()
    for _ in range(2):
        with pytest.raises(ValueError, match="verified Zulip bot user ID"):
            await adapter._poll_once()
        assert adapter.last_event_id == 500
        assert not adapter.events

    await adapter._poll_once()

    assert [url for url, _ in adapter._client.get_calls] == [
        f"{adapter.api_base}/users/me",
        f"{adapter.api_base}/events",
        *[f"{adapter.api_base}/users/me"] * 3,
        f"{adapter.api_base}/events",
    ]
    assert adapter._client.get_calls[-1][1]["params"] == {"queue_id": "fresh", "last_event_id": 500}
    assert len(adapter.events) == 1
    assert adapter.last_event_id == 9001


@pytest.mark.asyncio
async def test_poll_once_reregisters_on_http_400_bad_event_queue_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse(
                {
                    "result": "success",
                    "queue_id": "queue-2",
                    "last_event_id": 500,
                }
            )
        ],
        get_responses=[
            FakeResponse(
                {
                    "result": "error",
                    "code": "BAD_EVENT_QUEUE_ID",
                    "msg": "Bad event queue ID: queue-1",
                },
                status_error=RuntimeError("400 Bad Request"),
                status_code=400,
            )
        ],
    )
    adapter.queue_id = "queue-1"
    adapter.last_event_id = 41

    await adapter._poll_once()

    assert adapter.queue_id == "queue-2"
    assert adapter.last_event_id == 500
    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
async def test_poll_once_raises_non_queue_http_400(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        get_responses=[
            FakeResponse(
                {"result": "error", "code": "BAD_REQUEST", "msg": "something else"},
                status_error=RuntimeError("400 Bad Request"),
                status_code=400,
            )
        ],
    )
    adapter.queue_id = "queue-1"
    adapter.last_event_id = 41

    with pytest.raises(RuntimeError, match="400 Bad Request"):
        await adapter._poll_once()

    assert adapter.queue_id == "queue-1"
    assert adapter._client.post_calls == []


@pytest.mark.asyncio
async def test_poll_loop_sleeps_and_continues_on_http_errors(adapter_module, monkeypatch):
    adapter = _make_adapter(adapter_module)
    adapter._stop_polling = asyncio.Event()
    calls = {"poll": 0, "sleep": 0}

    async def fail_then_stop():
        calls["poll"] += 1
        if calls["poll"] == 1:
            raise RuntimeError("network down")
        adapter._stop_polling.set()

    async def record_sleep():
        calls["sleep"] += 1

    adapter._poll_once = fail_then_stop
    adapter._sleep_after_poll_error = record_sleep

    await adapter._poll_loop()

    assert calls == {"poll": 2, "sleep": 1}


@pytest.mark.asyncio
async def test_disconnect_cancels_poll_task_closes_client_and_marks_disconnected(
    adapter_module,
):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient()
    adapter._stop_polling = asyncio.Event()
    marks = []
    adapter._mark_disconnected = lambda: marks.append("disconnected")

    async def idle():
        await asyncio.Event().wait()

    adapter._poll_task = asyncio.create_task(idle())

    await adapter.disconnect()

    assert adapter._poll_task is None
    assert adapter._client is None
    assert FakeAsyncClient.instances[-1].closed is True
    assert marks == ["disconnected"]


def _base_message(**overrides):
    message = {
        "id": 1001,
        "type": "private",
        "content": "hello Hermes",
        "sender_email": "alice@example.com",
        "sender_full_name": "Alice Example",
        "sender_id": 123,
        "display_recipient": [
            {"id": 123, "email": "alice@example.com", "full_name": "Alice Example"},
            {"id": 99, "email": "bot@example.com", "full_name": "Hermes Bot"},
        ],
        "recipient_id": 555,
        "flags": [],
        "permalink": "https://example.zulipchat.com/#narrow/dm/555",
    }
    message.update(overrides)
    return message


def _stream_message(**overrides):
    message = _base_message(
        type="stream",
        content="hello from stream",
        display_recipient="engineering",
        stream_id=42,
        topic="release plan",
        recipient_id=777,
        permalink="https://example.zulipchat.com/#narrow/stream/42-engineering/topic/release.20plan",
    )
    message.update(overrides)
    return message


def _message_event(message):
    return {"id": 9001, "type": "message", "op": "add", "message": message}


def _event_source(event):
    return event.source if hasattr(event, "source") else event["source"]


def _make_recording_adapter(adapter_module, *, extra=None):
    config_extra = {
        "site_url": "https://example.zulipchat.com/",
        "bot_email": "bot@example.com",
        "api_key": "test-api-key",  # pragma: allowlist secret
        "allowed_emails": ["alice@example.com"],
    }
    if extra:
        config_extra.update(extra)
    adapter = adapter_module.ZulipAdapter(FakePlatformConfig(extra=config_extra))
    adapter.bot_user_id = "99"
    adapter.bot_full_name = "Hermes Bot"
    adapter.events = []

    async def handle_message(event):
        adapter.events.append(event)

    adapter.handle_message = handle_message
    return adapter


def test_is_authorized_fails_closed_without_allowlists(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"allowed_emails": []})
    adapter.allowed_emails = set()
    adapter.allowed_user_ids = set()

    assert adapter._is_authorized(_base_message()) is False


def test_is_authorized_matches_email_case_insensitively(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"allowed_emails": ["Alice@Example.com"]})

    assert adapter._is_authorized(_base_message(sender_email="ALICE@EXAMPLE.COM")) is True


def test_is_authorized_matches_user_id_allowlist(adapter_module):
    adapter = _make_recording_adapter(
        adapter_module,
        extra={"allowed_emails": [], "allowed_user_ids": ["123"]},
    )

    assert adapter._is_authorized(_base_message(sender_email="mallory@example.com")) is True


def test_is_self_message_matches_bot_email_and_user_id(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    assert adapter._is_self_message(_base_message(sender_email="BOT@example.com")) is True
    assert adapter._is_self_message(_base_message(sender_id=99, sender_email="other@example.com")) is True
    assert adapter._is_self_message(_base_message(sender_id=123)) is False


@pytest.mark.asyncio
async def test_unauthorized_dm_sends_denial(adapter_module):
    adapter = _make_recording_adapter(adapter_module)
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append((chat_id, content, metadata))
        return types.SimpleNamespace(success=True)

    adapter.send = send
    await adapter._handle_zulip_message_event(
        _message_event(_base_message(sender_email="mallory@example.com", sender_id=666))
    )

    assert adapter.events == []
    assert sent[0][0] == "dm:666"
    assert sent[0][1] == adapter_module.UNAUTHORIZED_DM_MESSAGE


@pytest.mark.asyncio
async def test_unauthorized_stream_is_ignored_without_denial(adapter_module):
    adapter = _make_recording_adapter(adapter_module)
    sent = []
    adapter.send = lambda *args, **kwargs: sent.append((args, kwargs))

    await adapter._handle_zulip_message_event(
        _message_event(_stream_message(sender_email="mallory@example.com", sender_id=666, flags=["mentioned"]))
    )

    assert adapter.events == []
    assert sent == []


@pytest.mark.asyncio
async def test_missing_allowlist_fails_closed_and_logs_no_message_body_or_api_key(
    adapter_module,
    caplog,
):
    adapter = _make_recording_adapter(adapter_module, extra={"allowed_emails": []})
    adapter.allowed_emails = set()
    adapter.allowed_user_ids = set()
    sent = []

    async def send(chat_id, content, reply_to=None, metadata=None):
        sent.append((chat_id, content, metadata))
        return types.SimpleNamespace(success=True)

    adapter.send = send

    with caplog.at_level("INFO", logger=adapter_module.__name__):
        await adapter._handle_zulip_message_event(
            _message_event(
                _base_message(
                    content="private request body",
                    sender_email="alice@example.com",
                    sender_id=123,
                )
            )
        )
        await adapter._handle_zulip_message_event(
            _message_event(
                _stream_message(
                    content="sensitive stream body",
                    sender_email="alice@example.com",
                    sender_id=123,
                    flags=["mentioned"],
                )
            )
        )

    assert adapter.events == []
    assert len(sent) == 1
    assert sent[0][0] == "dm:123"
    assert sent[0][1] == adapter_module.UNAUTHORIZED_DM_MESSAGE
    assert sent[0][2]["zulip_sender_email"] == "alice@example.com"
    assert "private request body" not in caplog.text
    assert "sensitive stream body" not in caplog.text
    assert "test-api-key" not in caplog.text


@pytest.mark.asyncio
async def test_dm_message_and_slash_command_are_accepted(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(_message_event(_base_message(content="hello")))
    await adapter._handle_zulip_message_event(_message_event(_base_message(id=1002, content="/status")))

    assert [event.content for event in adapter.events] == ["hello", "/status"]
    assert [_event_source(event)["chat_id"] for event in adapter.events] == ["dm:123", "dm:123"]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="Changing public-share ownership requires POSIX root",
)
def test_root_published_images_inherit_share_owner_and_restricted_modes(
    adapter_module, monkeypatch, tmp_path,
):
    public_dir = tmp_path / "public"
    public_dir.mkdir()
    os.chown(public_dir, 65534, 65534)
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_DIR", str(public_dir))
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_BASE_URL", "https://files.example.com")
    adapter = _make_adapter(adapter_module)
    source = tmp_path / "image.png"
    for body in (b"first image", b"second image", b"first image"):
        source.write_bytes(body)
        name = hashlib.sha256(body).hexdigest() + ".png"
        existing = public_dir / "_by_sha256" / name
        if existing.exists():
            os.chown(existing, 0, 0)
            os.chmod(existing, 0o600)
        url = adapter._publish_attachment_for_external_fetch(
            source, media_type="image/png", message_id="1001", filename=source.name
        )
        assert url == f"https://files.example.com/_by_sha256/{name}"
        directory = public_dir / "_by_sha256"
        target = directory / name
        assert target.read_bytes() == body
        assert (directory.stat().st_uid, directory.stat().st_gid) == (65534, 65534)
        assert (target.stat().st_uid, target.stat().st_gid) == (65534, 65534)
        assert stat.S_IMODE(directory.stat().st_mode) == 0o550
        assert stat.S_IMODE(target.stat().st_mode) == 0o440


def test_nonroot_publication_does_not_change_share_permissions(
    adapter_module, monkeypatch, tmp_path,
):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    def unexpected_permission_change(*args):
        pytest.fail("Non-root publication must not chown or chmod shared files")
    monkeypatch.setattr(os, "chown", unexpected_permission_change, raising=False)
    monkeypatch.setattr(os, "chmod", unexpected_permission_change)
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_DIR", str(tmp_path / "public"))
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_BASE_URL", "https://files.example.com")
    adapter = _make_adapter(adapter_module)
    source = tmp_path / "image.png"
    source.write_bytes(b"image")
    assert adapter._publish_attachment_for_external_fetch(
        source, media_type="image/png", message_id="1001", filename=source.name
    ).startswith("https://files.example.com/_by_sha256/")


def test_publish_multiple_images_to_writable_mirror(adapter_module, monkeypatch, tmp_path):
    public_dir = tmp_path / "public"
    base_url = "https://files.example.com"
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_DIR", str(public_dir))
    monkeypatch.setenv("ZULIP_ATTACHMENT_PUBLIC_BASE_URL", base_url)
    adapter = _make_adapter(adapter_module)
    source = tmp_path / "image.png"

    for body in (b"first image", b"second image"):
        source.write_bytes(body)
        url = adapter._publish_attachment_for_external_fetch(
            source, media_type="image/png", message_id="1001", filename=source.name
        )
        name = hashlib.sha256(body).hexdigest() + ".png"
        assert url == f"{base_url}/_by_sha256/{name}"
        assert (public_dir / "_by_sha256" / name).read_bytes() == body


@pytest.mark.asyncio
async def test_allowed_image_attachment_is_downloaded_to_cache_and_exposed_as_media(
    adapter_module,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_recording_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        get_responses=[
            FakeResponse(
                content=b"fake png bytes",
                headers={"content-type": "image/png", "content-length": "14"},
            )
        ]
    )

    await adapter._handle_zulip_message_event(
        _message_event(
            _base_message(
                content='Please inspect <a href="/user_uploads/1/ab/screenshot.png">screenshot.png</a>'
            )
        )
    )

    assert len(adapter.events) == 1
    event = adapter.events[0]
    assert event.media_types == ["image/png"]
    assert len(event.media_urls) == 1
    saved_path = event.media_urls[0]
    assert saved_path.startswith(str(tmp_path / "gateway" / "incoming" / "zulip" / "1001"))
    assert saved_path.endswith("screenshot.png")
    assert (tmp_path / "gateway" / "incoming" / "zulip" / "1001" / "screenshot.png").read_bytes() == b"fake png bytes"
    assert "[Attachment: screenshot.png]" in event.content
    assert saved_path in event.content
    assert adapter._client.get_calls == [
        (
            "https://example.zulipchat.com/user_uploads/1/ab/screenshot.png",
            {"follow_redirects": True},
        )
    ]


@pytest.mark.asyncio
async def test_unauthorized_attachment_is_not_downloaded(adapter_module):
    adapter = _make_recording_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        get_responses=[FakeResponse(content=b"should not be fetched")]
    )

    await adapter._handle_zulip_message_event(
        _message_event(
            _base_message(
                sender_email="mallory@example.com",
                sender_id=666,
                content='look <a href="/user_uploads/1/ab/screenshot.png">screenshot.png</a>',
            )
        )
    )

    assert adapter.events == []
    assert adapter._client.get_calls == []


@pytest.mark.asyncio
async def test_markdown_attachment_links_are_downloaded_and_filenames_are_sanitized(
    adapter_module,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_recording_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        get_responses=[
            FakeResponse(content=b"pdf", headers={"content-type": "application/pdf"})
        ]
    )

    await adapter._handle_zulip_message_event(
        _message_event(
            _base_message(
                content="review [bad/name.pdf](/user_uploads/1/ab/bad%2Fname.pdf)"
            )
        )
    )

    event = adapter.events[0]
    assert event.media_types == ["application/pdf"]
    assert event.media_urls[0].endswith("bad_name.pdf")
    assert ".." not in event.media_urls[0]
    assert (tmp_path / "gateway" / "incoming" / "zulip" / "1001" / "bad_name.pdf").read_bytes() == b"pdf"


@pytest.mark.asyncio
async def test_multiple_attachments_respect_count_cap(adapter_module, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_recording_adapter(adapter_module, extra={"attachment_max_count": 1})
    adapter._client = FakeAsyncClient(
        get_responses=[FakeResponse(content=b"one", headers={"content-type": "text/plain"})]
    )

    await adapter._handle_zulip_message_event(
        _message_event(
            _base_message(
                content="one /user_uploads/1/ab/one.txt two /user_uploads/1/ab/two.txt"
            )
        )
    )

    event = adapter.events[0]
    assert len(event.media_urls) == 1
    assert event.media_urls[0].endswith("one.txt")
    assert len(adapter._client.get_calls) == 1


@pytest.mark.asyncio
async def test_attachment_download_rejects_external_and_oversized_files(
    adapter_module,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_recording_adapter(
        adapter_module,
        extra={"attachment_max_bytes": 5},
    )
    adapter._client = FakeAsyncClient(
        get_responses=[
            FakeResponse(
                content=b"too large",
                headers={"content-type": "image/png", "content-length": "9"},
            )
        ]
    )

    await adapter._handle_zulip_message_event(
        _message_event(
            _base_message(
                content=(
                    'external <a href="https://evil.example/user_uploads/1/ab/evil.png">evil</a> '
                    'large <a href="/user_uploads/1/ab/large.png">large.png</a>'
                )
            )
        )
    )

    assert len(adapter.events) == 1
    event = adapter.events[0]
    assert event.media_urls == []
    assert event.media_types == []
    assert "[Attachment skipped: large.png exceeds 5 bytes]" in event.content
    assert adapter._client.get_calls == [
        (
            "https://example.zulipchat.com/user_uploads/1/ab/large.png",
            {"follow_redirects": True},
        )
    ]
    assert not list((tmp_path / "gateway" / "incoming" / "zulip").glob("**/*"))


@pytest.mark.asyncio
async def test_stream_without_mention_ignored_by_default(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(_message_event(_stream_message(content="hello")))
    await adapter._handle_zulip_message_event(_message_event(_stream_message(id=1002, content="/status")))

    assert adapter.events == []


@pytest.mark.asyncio
async def test_stream_without_mention_accepted_when_respond_to_all_enabled(adapter_module):
    adapter = _make_recording_adapter(
        adapter_module,
        extra={"respond_to_all_authorized_stream_messages": True},
    )

    await adapter._handle_zulip_message_event(_message_event(_stream_message(content="hello")))
    await adapter._handle_zulip_message_event(_message_event(_stream_message(id=1002, content="/status")))

    assert [event.content for event in adapter.events] == ["hello", "/status"]
    assert [_event_source(event)["chat_id"] for event in adapter.events] == [
        "stream:42:topic:release%20plan",
        "stream:42:topic:release%20plan",
    ]


@pytest.mark.asyncio
async def test_stream_with_mention_is_accepted_and_leading_mention_stripped(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(
        _message_event(_stream_message(content="@**Hermes Bot** please summarize", flags=["mentioned"]))
    )

    assert len(adapter.events) == 1
    event = adapter.events[0]
    source = _event_source(event)
    assert event.content == "please summarize"
    assert source["platform"] == "zulip"
    assert source["chat_id"] == "stream:42:topic:release%20plan"
    assert source["chat_name"] == "engineering / release plan"
    assert source["chat_type"] == "group"
    assert source["user_id"] == "123"
    assert source["user_name"] == "Alice Example"
    assert source["metadata"]["zulip_message_id"] == 1001
    assert source["metadata"]["zulip_sender_email"] == "alice@example.com"
    assert source["metadata"]["zulip_sender_id"] == 123
    assert source["metadata"]["zulip_stream_id"] == 42
    assert source["metadata"]["zulip_stream_name"] == "engineering"
    assert source["metadata"]["zulip_topic"] == "release plan"
    assert source["metadata"]["zulip_recipient_id"] == 777
    assert source["metadata"]["zulip_permalink"]


@pytest.mark.asyncio
async def test_stream_slash_command_strips_leading_mention(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(
        _message_event(_stream_message(content="@**Hermes Bot** /status", flags=["mentioned"]))
    )

    assert [event.content for event in adapter.events] == ["/status"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        {"id": 1, "type": "message", "op": "update", "message": _base_message(content="edited")},
        {"id": 2, "type": "message", "op": "delete", "message": _base_message(content="deleted")},
        {"id": 3, "type": "reaction", "message": _base_message(content="reacted")},
        {"id": 4, "type": "message", "message": {"op": "reaction", **_base_message(content="reacted")}},
    ],
)
async def test_reaction_edit_delete_events_are_ignored(adapter_module, event):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(event)

    assert adapter.events == []


def test_stream_chat_ids_are_stable_per_stream_topic_and_safely_encoded(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    same_a = adapter._stream_chat_id(_stream_message(topic="release plan"))
    same_b = adapter._stream_chat_id(_stream_message(topic="release plan"))
    different = adapter._stream_chat_id(_stream_message(topic="release/plan:Δ"))

    assert same_a == same_b
    assert same_a != different
    assert same_a == "stream:42:topic:release%20plan"
    assert different == "stream:42:topic:release%2Fplan%3A%CE%94"


def test_dm_chat_ids_are_stable_and_distinct_from_streams(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    same_a = adapter._dm_chat_id(_base_message(recipient_id=555))
    same_b = adapter._dm_chat_id(_base_message(recipient_id=555))
    sorted_group_dm = adapter._dm_chat_id(
        _base_message(
            recipient_id=None,
            display_recipient=[
                {"id": 99, "email": "bot@example.com", "full_name": "Hermes Bot"},
                {"id": 123, "email": "alice@example.com", "full_name": "Alice"},
            ],
        )
    )

    assert same_a == same_b == "dm:123"
    assert sorted_group_dm == "dm:123"
    assert not same_a.startswith("stream:")


@pytest.mark.asyncio
async def test_direct_reply_metadata_accepts_stream_message_without_mention(adapter_module):
    adapter = _make_recording_adapter(adapter_module)

    await adapter._handle_zulip_message_event(
        _message_event(_stream_message(content="following up", reply_to_sender_id=99))
    )

    assert [event.content for event in adapter.events] == ["following up"]


@pytest.mark.asyncio
async def test_send_stream_uses_metadata_payload_and_returns_last_message_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success", "id": 100}),
        ]
    )

    result = await adapter.send(
        "stream:ignored:topic:ignored",
        "hello stream",
        metadata={
            "zulip_stream_id": 42,
            "zulip_stream_name": "engineering",
            "zulip_topic": "release plan",
        },
    )

    assert result.success is True
    assert result.message_id == 100
    assert adapter._client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/messages",
            {
                "data": {
                    "type": "stream",
                    "to": "42",
                    "topic": "release plan",
                    "content": "hello stream",
                }
            },
        )
    ]


@pytest.mark.asyncio
async def test_send_stream_falls_back_to_canonical_chat_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success", "id": 101})]
    )

    result = await adapter.send("stream:42:topic:release%20plan", "hello")

    assert result.success is True
    assert adapter._client.post_calls[0][1]["data"] == {
        "type": "stream",
        "to": "42",
        "topic": "release plan",
        "content": "hello",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chat_id", "expected_to"),
    [
        ("dm_user:123", [123]),
        ("dm_email:owner@example.com", ["owner@example.com"]),
    ],
)
async def test_send_home_dm_chat_ids_route_to_direct_targets(
    adapter_module,
    chat_id,
    expected_to,
):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success", "id": 102})]
    )

    result = await adapter.send(chat_id, "home delivery")

    assert result.success is True
    assert adapter._client.post_calls[0][1]["data"] == {
        "type": "direct",
        "to": adapter_module.json.dumps(expected_to),
        "content": "home delivery",
    }


@pytest.mark.asyncio
async def test_send_dm_uses_metadata_sender_before_canonical_chat_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success", "id": 103})]
    )

    result = await adapter.send(
        "dm:555",
        "reply",
        metadata={"zulip_sender_id": 123, "zulip_sender_email": "alice@example.com"},
    )

    assert result.success is True
    assert adapter._client.post_calls[0][1]["data"] == {
        "type": "direct",
        "to": "[123]",
        "content": "reply",
    }


@pytest.mark.asyncio
async def test_send_typing_stream_uses_metadata_target(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success"})]
    )

    await adapter.send_typing(
        "stream:ignored:topic:ignored",
        metadata={"zulip_stream_id": 42, "zulip_topic": "release plan"},
    )

    assert adapter._client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/typing",
            {"data": {"type": "stream", "op": "start", "stream_id": 42, "topic": "release plan"}},
        )
    ]


@pytest.mark.asyncio
async def test_stop_typing_stream_falls_back_to_canonical_chat_id(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success"})]
    )

    await adapter.stop_typing("stream:42:topic:release%20plan")

    assert adapter._client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/typing",
            {"data": {"type": "stream", "op": "stop", "stream_id": 42, "topic": "release plan"}},
        )
    ]


@pytest.mark.asyncio
async def test_send_typing_direct_uses_numeric_targets(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[FakeResponse({"result": "success"})]
    )

    await adapter.send_typing("dm_user:123")

    assert adapter._client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/typing",
            {"data": {"type": "direct", "op": "start", "to": "[123]"}},
        )
    ]


@pytest.mark.asyncio
async def test_send_typing_ignores_unresolvable_email_targets(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient()

    await adapter.send_typing("dm_email:owner@example.com")

    assert adapter._client.post_calls == []


@pytest.mark.asyncio
async def test_send_typing_swallows_zulip_errors(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(post_responses=[RuntimeError("network down")])

    await adapter.send_typing("stream:42:topic:release%20plan")

    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
async def test_send_splits_long_content_without_part_prefixes(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter.max_message_chars = 12
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success", "id": 1}),
            FakeResponse({"result": "success", "id": 2}),
        ]
    )

    result = await adapter.send("dm_user:123", "first\n\nsecond")

    assert result.success is True
    assert result.message_id == 2
    contents = [call[1]["data"]["content"] for call in adapter._client.post_calls]
    assert contents == ["first\n\n", "second"]
    assert all("part" not in content.lower() for content in contents)
    assert all(len(content) <= 12 for content in contents)


def test_split_message_hard_splits_oversized_paragraph(adapter_module):
    chunks = adapter_module._split_message("abcdefghijklmnop", 5)

    assert chunks == ["abcde", "fghij", "klmno", "p"]
    assert all(len(chunk) <= 5 for chunk in chunks)


def test_split_message_keeps_fenced_code_block_together_when_possible(adapter_module):
    content = "intro\n\n```python\nprint('hi')\n```\n\noutro"
    chunks = adapter_module._split_message(content, 30)

    assert "```python\nprint('hi')\n```\n\n" in chunks
    assert all(len(chunk) <= 30 for chunk in chunks)


@pytest.mark.asyncio
async def test_send_zulip_error_returns_failure_and_stops(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter.max_message_chars = 3
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success", "id": 1}),
            FakeResponse({"result": "error", "msg": "too long"}),
            FakeResponse({"result": "success", "id": 3}),
        ]
    )

    result = await adapter.send("dm_user:123", "abcdefghi")

    assert result.success is False
    assert result.error == "too long"
    assert len(adapter._client.post_calls) == 2


@pytest.mark.asyncio
async def test_send_http_exception_returns_failure(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(post_responses=[RuntimeError("network down")])

    result = await adapter.send("dm_user:123", "hello")

    assert result.success is False
    assert result.error == "network down"
    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
async def test_send_status_error_returns_failure_without_retry(adapter_module):
    adapter = _make_adapter(adapter_module)
    adapter._client = FakeAsyncClient(
        post_responses=[
            FakeResponse({"result": "success"}, status_error=RuntimeError("403 forbidden")),
            FakeResponse({"result": "success", "id": 2}),
        ]
    )

    result = await adapter.send("dm_user:123", "hello")

    assert result.success is False
    assert result.error == "403 forbidden"
    assert len(adapter._client.post_calls) == 1


@pytest.mark.asyncio
async def test_standalone_sender_uses_home_dm_and_closes_client(adapter_module, monkeypatch):
    _patch_httpx_client(
        adapter_module,
        monkeypatch,
        post_responses=[FakeResponse({"result": "success", "id": 777})],
    )
    config = FakePlatformConfig(
        extra={
            "site_url": "https://example.zulipchat.com/",
            "bot_email": "bot@example.com",
            "api_key": "test-api-key",  # pragma: allowlist secret
            "home_email": "owner@example.com",
        }
    )

    result = await adapter_module._standalone_send(config, None, "cron message")

    client = FakeAsyncClient.instances[0]
    assert result == {"success": True, "message_id": 777}
    assert client.closed is True
    assert client.post_calls == [
        (
            "https://example.zulipchat.com/api/v1/messages",
            {
                "data": {
                    "type": "direct",
                    "to": '["owner@example.com"]',
                    "content": "cron message",
                }
            },
        )
    ]


@pytest.mark.asyncio
async def test_standalone_sender_fails_clearly_without_home_target(
    adapter_module,
    monkeypatch,
):
    monkeypatch.setattr(
        adapter_module,
        "httpx",
        types.SimpleNamespace(AsyncClient=lambda **kwargs: None),
    )
    config = FakePlatformConfig(
        extra={
            "site_url": "https://example.zulipchat.com/",
            "bot_email": "bot@example.com",
            "api_key": "test-api-key",  # pragma: allowlist secret
        }
    )

    result = await adapter_module._standalone_send(config, None, "cron message")

    assert result == {
        "success": False,
        "error": "Zulip home DM is not configured",
    }


def _install_fake_secret_scope(monkeypatch, secrets, *, unscoped_error=False):
    agent_module = types.ModuleType("agent")
    scope_module = types.ModuleType("agent.secret_scope")

    class UnscopedSecretError(RuntimeError):
        pass

    def get_secret(name, default=None):
        if unscoped_error:
            raise UnscopedSecretError(name)
        return secrets.get(name, default)

    scope_module.UnscopedSecretError = UnscopedSecretError
    scope_module.get_secret = get_secret
    monkeypatch.setitem(sys.modules, "agent", agent_module)
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope_module)


def test_secret_scope_values_override_process_env(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_ALLOWED_EMAILS", "default@example.com")
    monkeypatch.setenv("ZULIP_HOME_CHANNEL", "dm_user:1")
    _install_fake_secret_scope(
        monkeypatch,
        {
            "ZULIP_SITE_URL": "https://profile.zulipchat.com/",
            "ZULIP_BOT_EMAIL": "profile-bot@example.com",
            "ZULIP_API_KEY": "profile-key",  # pragma: allowlist secret
            "ZULIP_ALLOWED_EMAILS": "profile-user@example.com",
            "ZULIP_HOME_CHANNEL": "dm_user:42",
            "ZULIP_BOT_FULL_NAME": "Hermes Marketing",
        },
    )

    adapter = adapter_module.ZulipAdapter(FakePlatformConfig())

    assert adapter.site_url == "https://profile.zulipchat.com"
    assert adapter.bot_email == "profile-bot@example.com"
    assert adapter.api_key == "profile-key"  # pragma: allowlist secret
    assert adapter.allowed_emails == {"profile-user@example.com"}
    assert adapter.home_channel == {"chat_id": "dm_user:42", "name": "Zulip Home"}
    assert adapter.bot_full_name == "Hermes Marketing"


def test_secret_scope_misses_do_not_leak_process_env(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_ALLOWED_EMAILS", "default@example.com")
    _install_fake_secret_scope(
        monkeypatch,
        {
            "ZULIP_SITE_URL": "https://profile.zulipchat.com/",
            "ZULIP_BOT_EMAIL": "profile-bot@example.com",
            "ZULIP_API_KEY": "profile-key",  # pragma: allowlist secret
        },
    )

    adapter = adapter_module.ZulipAdapter(FakePlatformConfig())

    assert adapter.allowed_emails == set()
    assert adapter.home_channel is None


def test_secret_scope_enables_platform_without_process_env(adapter_module, monkeypatch):
    _install_fake_secret_scope(
        monkeypatch,
        {
            "ZULIP_SITE_URL": "https://profile.zulipchat.com/",
            "ZULIP_BOT_EMAIL": "profile-bot@example.com",
            "ZULIP_API_KEY": "profile-key",  # pragma: allowlist secret
            "ZULIP_ALLOWED_USER_IDS": "42",
        },
    )

    extra = adapter_module._env_enablement()

    assert extra is not None
    assert extra["site_url"] == "https://profile.zulipchat.com"
    assert extra["bot_email"] == "profile-bot@example.com"
    assert extra["allowed_user_ids"] == ["42"]


def test_unscoped_secret_error_falls_back_to_process_env(adapter_module, monkeypatch):
    _set_base_env(monkeypatch)
    monkeypatch.setenv("ZULIP_ALLOWED_EMAILS", "default@example.com")
    _install_fake_secret_scope(monkeypatch, {}, unscoped_error=True)

    adapter = adapter_module.ZulipAdapter(FakePlatformConfig())

    assert adapter.site_url == "https://example.zulipchat.com"
    assert adapter.bot_email == "bot@example.com"
    assert adapter.allowed_emails == {"default@example.com"}


def test_api_token_exposes_credential_fingerprint_material(adapter_module):
    adapter = _make_adapter(adapter_module)

    assert adapter.api_token == (
        "https://example.zulipchat.com|bot@example.com|test-api-key"
    )


def test_api_token_is_none_without_credentials(adapter_module):
    adapter = adapter_module.ZulipAdapter(FakePlatformConfig())

    assert adapter.api_token is None


def test_attachment_cache_dir_uses_profile_hermes_home(adapter_module, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "default"))
    constants_module = types.ModuleType("hermes_constants")
    constants_module.get_hermes_home = lambda: tmp_path / "profiles" / "marketing"
    monkeypatch.setitem(sys.modules, "hermes_constants", constants_module)

    cache_dir = adapter_module.ZulipAdapter._attachment_cache_dir("123")

    assert cache_dir == (
        tmp_path / "profiles" / "marketing" / "gateway" / "incoming" / "zulip" / "123"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_is_bot", [False, True])
@pytest.mark.parametrize("message_type", ["stream", "private"])
async def test_named_peer_requires_and_accepts_direct_mention(adapter_module, sender_is_bot, message_type):
    adapter = _make_recording_adapter(adapter_module, extra={"peer_user_ids": [456]})
    message = _base_message(type=message_type, sender_id=456, sender_email="peer@example.com", sender_is_bot=sender_is_bot)
    await adapter._handle_zulip_message_event(_message_event(message))
    assert adapter.events == []
    message["content"] = "hello @**Hermes Bot|99** please help"
    await adapter._handle_zulip_message_event(_message_event(message))
    assert len(adapter.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_is_bot", [False, True])
@pytest.mark.parametrize("message_type", ["stream", "private"])
@pytest.mark.parametrize("content", [
    "please @**Hermes Bot** help",
    "@**Other Bot** please @**Hermes Bot|99** help",
    "please @**Renamed Identity|99** help",
    '<p>please <span data-user-id="99" class="user-mention">@Hermes Bot</span> help</p>',
])
async def test_peer_direct_mention_formats(adapter_module, sender_is_bot, message_type, content):
    adapter = _make_recording_adapter(adapter_module, extra={"peer_user_ids": [456]})
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        type=message_type, sender_id=456, sender_email="peer@example.com",
        sender_is_bot=sender_is_bot, content=content,
    )))
    assert len(adapter.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("sender_is_bot", [False, True])
@pytest.mark.parametrize("message_type", ["stream", "private"])
@pytest.mark.parametrize("content", [
    "no mention", "@**all** help", "@**channel** help", "@**topic** help",
    "@**Hermes Bot|88** help", "@**Other Bot** help", r"\@**Hermes Bot** help",
    "> @**Hermes Bot** help", "```quote\n@**Hermes Bot**\n```",
    "~~~python\n@**Hermes Bot|99**\n~~~", "`@**Hermes Bot**` help",
    "    @**Hermes Bot** help",
    '```html\n<span class="user-mention" data-user-id="99">@Hermes Bot</span>\n```',
    '`<span class="user-mention" data-user-id="99">@Hermes Bot</span>`',
    '> <span class="user-mention" data-user-id="99">@Hermes Bot</span>',
    '<span class="user-mention" data-user-id="88">@Hermes Bot</span>',
    '<span class="user-mention" data-user-id="all">@all</span>',
    '<span data-user-id="99">@Hermes Bot</span>',
    '<blockquote><span class="user-mention" data-user-id="99">@Hermes Bot</span></blockquote>',
    '<pre><code><span class="user-mention" data-user-id="99">@Hermes Bot</span></code></pre>',
])
async def test_peer_non_direct_invocations_are_silent(
    adapter_module, sender_is_bot, message_type, content,
):
    # Even peers overlapping the human allowlist must use strict invocation.
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [123], "respond_to_all_authorized_stream_messages": True,
    })
    async def no_send(*args, **kwargs):
        pytest.fail("Rejected peer input must not send a denial")
    adapter.send = no_send
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        type=message_type, sender_is_bot=sender_is_bot, content=content,
        flags=["mentioned", "wildcard_mentioned"], reply_to_sender_id=99,
    )))
    assert adapter.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["stream", "private"])
@pytest.mark.parametrize("sender_is_bot", [False, True])
@pytest.mark.parametrize("content", [
    "@**Hermes Bot** /approve", "@**Hermes Bot|99**: /status",
    "@**Hermes Bot** @**Hermes Bot|99** /reset",
    "/restart @**Hermes Bot**",
    '<p><span class="user-mention" data-user-id="99">@Hermes Bot</span> /deny</p>',
    '<p><span class="user-mention" data-user-id="99">@Hermes Bot</span>: /deny</p>',
])
async def test_peers_cannot_execute_commands(adapter_module, message_type, sender_is_bot, content):
    adapter = _make_recording_adapter(adapter_module, extra={"peer_user_ids": [123]})
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        type=message_type, sender_is_bot=sender_is_bot, content=content,
    )))
    assert adapter.events == []


@pytest.mark.asyncio
async def test_strict_mode_keeps_html_in_raw_markdown(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"require_direct_mention": True})
    example = "```html\n<p>Hello <strong>world</strong></p>\n```"

    await adapter._handle_zulip_message_event(_message_event(_stream_message(
        content=f"@**Hermes Bot|99** review this\n{example}",
        content_type="text/x-markdown",
    )))

    assert len(adapter.events) == 1
    event = adapter.events[0]
    assert event.content == f"review this\n{example}"


@pytest.mark.asyncio
async def test_strict_unauthorized_unmentioned_dm_is_silent(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"require_direct_mention": True})

    async def no_send(*args, **kwargs):
        pytest.fail("An unmentioned DM must not trigger even an authorization denial")

    adapter.send = no_send
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        type="private", sender_id=666, sender_email="unknown@example.com", content="hello",
    )))
    assert adapter.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("message_type", ["stream", "private"])
async def test_strict_humans_require_direct_mention_even_in_all_stream_mode(adapter_module, message_type):
    adapter = _make_recording_adapter(adapter_module, extra={
        "require_direct_mention": True, "respond_to_all_authorized_stream_messages": True,
    })
    for content in ["hello", "@**all** hello", "@**Hermes Bot|88** hello"]:
        await adapter._handle_zulip_message_event(_message_event(_base_message(
            type=message_type, content=content, flags=["mentioned"], reply_to_sender_id=99,
        )))
    assert adapter.events == []
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        type=message_type, content="@**Hermes Bot|99** /status",
    )))
    assert [event.content for event in adapter.events] == ["/status"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bot_flag", ["sender_is_bot", "is_bot"])
async def test_unlisted_bots_are_silent_even_if_email_authorized(adapter_module, bot_flag):
    adapter = _make_recording_adapter(adapter_module, extra={"peer_user_ids": [456]})
    async def no_send(*args, **kwargs):
        pytest.fail("Unlisted bots must not receive denial replies")
    adapter.send = no_send
    for sender_email in ["alice@example.com", "peer@example.com", "unknown@example.com"]:
        await adapter._handle_zulip_message_event(_message_event(_base_message(
            sender_email=sender_email, content="@**Hermes Bot** hello", **{bot_flag: True},
        )))
    assert adapter.events == []


@pytest.mark.asyncio
async def test_peer_self_message_is_always_ignored(adapter_module):
    adapter = _make_recording_adapter(adapter_module, extra={"peer_user_ids": [99]})
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        sender_id=99, sender_email="other@example.com", content="@**Hermes Bot** hello",
    )))
    assert adapter.events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [
    {"user_id": 123}, {"user": {"id": 123, "email": "alice@example.com"}}, {"user": 123},
])
async def test_peer_reactions_never_resolve_approvals(adapter_module, monkeypatch, identity):
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [123], "allowed_user_ids": [123],
    })
    approval = types.ModuleType("tools.approval")
    def no_approval(*args, **kwargs):
        pytest.fail("Peer must not resolve approvals, even if also human-allowlisted")
    monkeypatch.setattr(approval, "resolve_gateway_approval", no_approval, raising=False)
    monkeypatch.setitem(sys.modules, "tools.approval", approval)
    adapter._approval_reactions["987"] = {"session_key": "pending"}
    await adapter._handle_zulip_reaction_event({
        "type": "reaction", "op": "add", "message_id": 987,
        "emoji_name": "thumbs_up", **identity,
    })
    assert "987" in adapter._approval_reactions


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type, content, accepted", [
    ("text/x-markdown", "hello @**Hermes Bot|99**", True),
    ("text/html", '<p><span class="user-mention" data-user-id="99">@Hermes Bot</span> help</p>', True),
    ("text/x-markdown", '<span class="user-mention" data-user-id="99">@Hermes Bot</span>', False),
    ("text/html", '<p>@**Hermes Bot** help</p>', False),
])
async def test_peer_mentions_respect_event_content_type(adapter_module, content_type, content, accepted):
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456], "allowed_emails": [],
    })
    await adapter._handle_zulip_message_event(_message_event(_base_message(
        sender_id=456, sender_email="peer@example.com", content=content, content_type=content_type,
    )))
    assert bool(adapter.events) is accepted


def test_peer_and_strict_settings_defaults_extra_and_env(adapter_module, monkeypatch):
    adapter = _make_recording_adapter(adapter_module)
    assert adapter.peer_user_ids == set()
    assert adapter.require_direct_mention is False
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456, "789", "alice@example.com", "-1", "0"],
        "require_direct_mention": True,
    })
    assert adapter.peer_user_ids == {"456", "789"}
    assert adapter.require_direct_mention is True
    monkeypatch.setenv("ZULIP_PEER_USER_IDS", " 321,654 ")
    monkeypatch.setenv("ZULIP_REQUIRE_DIRECT_MENTION", "false")
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456], "require_direct_mention": True,
    })
    assert adapter.peer_user_ids == {"321", "654"}
    assert adapter.require_direct_mention is False


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type", ["text/x-markdown", None])
@pytest.mark.parametrize("is_peer", [False, True])
async def test_direct_mention_preserves_fenced_html(adapter_module, content_type, is_peer):
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456], "require_direct_mention": not is_peer,
    })
    body = "Review this\n```html\n<p>Hello <strong>world</strong></p>\n```"
    message = _base_message(content=f"@**Hermes Bot|99** {body}", content_type=content_type)
    if is_peer:
        message.update(sender_id=456, sender_email="peer@example.com")
    await adapter._handle_zulip_message_event(_message_event(message))
    assert adapter.events[0].content == body


@pytest.mark.asyncio
@pytest.mark.parametrize("is_peer", [False, True])
async def test_rendered_direct_mention_preserves_upload(adapter_module, monkeypatch, tmp_path, is_peer):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456], "require_direct_mention": not is_peer,
    })
    adapter._client = FakeAsyncClient(get_responses=[FakeResponse(content=b"pdf bytes")])
    message = _base_message(
        content_type="text/html",
        content=(
            '<p><span class="user-mention" data-user-id="99">@Hermes Bot</span> '
            '<a href="/user_uploads/1/ab/sample.pdf">sample.pdf</a></p>'
        ),
    )
    if is_peer:
        message.update(sender_id=456, sender_email="peer@example.com", sender_is_bot=True)

    await adapter._handle_zulip_message_event(_message_event(message))

    event = adapter.events[0]
    assert event.content.startswith("sample.pdf\n[Attachment: sample.pdf]")
    assert Path(event.media_urls[0]).read_bytes() == b"pdf bytes"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_peer", [False, True])
async def test_rendered_direct_mention_preserves_external_links(adapter_module, is_peer):
    adapter = _make_recording_adapter(adapter_module, extra={
        "peer_user_ids": [456], "require_direct_mention": not is_peer,
    })
    message = _base_message(
        content_type="text/html",
        content=(
            '<p><span class="user-mention" data-user-id="99">@Hermes Bot</span> '
            'summarize <a href="https://example.com/report?a=1&amp;b=2">this <b>report</b></a> '
            'and <a href="https://example.com/news">https://example.com/news</a></p>'
        ),
    )
    if is_peer:
        message.update(sender_id=456, sender_email="peer@example.com", sender_is_bot=True)

    await adapter._handle_zulip_message_event(_message_event(message))

    assert adapter.events[0].content == (
        "summarize this report (https://example.com/report?a=1&b=2) and https://example.com/news"
    )
