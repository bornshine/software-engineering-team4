from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel, Field

from app.config import Settings
from app.db import Database
from app.errors import WorkbenchError
from app.events import EventBus
from app.llm import (
    EmptyBodyRetryableError,
    LLMClient,
    LLMResponse,
    LLMTransport,
    ModelPoolManager,
    TransportError,
    TruncationError,
    extract_json_payload,
    is_loopback_url,
)
from app.models.llm import ModelEntry, ModelPoolUpdateRequest, ModelScanRequest, SlotBindings


class SampleSchema(BaseModel):
    title: str = Field(..., min_length=2)
    score: int = Field(..., ge=1, le=10)


def _make_env(tmp_path: Path) -> tuple[Settings, Database, EventBus]:
    data_dir = tmp_path / "data"
    pool_path = tmp_path / "pool" / "model_pool.json"
    base = Settings.from_env()
    settings = replace(
        base,
        data_dir=data_dir,
        db_path=data_dir / "app.db",
        specs_dir=data_dir / "specs",
        sandboxes_dir=data_dir / "sandboxes",
        workspaces_dir=data_dir / "workspaces",
        history_dir=data_dir / "history",
        model_pool_path=pool_path,
        external_engine_plugins_dir=tmp_path / "plugins",
        extra_engine_plugin_dirs=(),
        llm_max_concurrency=2,
        reasoning_char_cap=100,
    )
    settings.ensure_dirs()
    db = Database(settings.db_path)
    bus = EventBus(db)
    return settings, db, bus


def _create_project(db: Database, project_id: str = "proj_test") -> None:
    db.create_project_row(
        project_id=project_id,
        project_name="测试项目",
        idea_text="一个俯视角动作地牢",
        execution_mode="real",
        time_budget_minutes=30.0,
        l1_state={},
        l2_state={},
        l3_state={},
    )


def _clear_provider_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "ANTHROPIC_API_KEY",
        "DEEPSEEK_API_KEY",
        "CUSTOM_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)


# ---------------------------------------------------------------------------
# 1. Zero keys persisted & dynamic key_present & no auto-probe on startup
# ---------------------------------------------------------------------------


def test_zero_keys_persisted_and_no_startup_probe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("WORKBENCH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("WORKBENCH_MODEL_POOL_PATH", str(tmp_path / "pool" / "model_pool.json"))
    secret = "sk-super-secret-never-persist-999"
    monkeypatch.setenv("OPENAI_API_KEY", secret)

    settings, db, _ = _make_env(tmp_path)
    probe_called = False

    class GuardTransport(LLMTransport):
        async def probe_entry(self, entry: ModelEntry) -> tuple[bool, float, str]:
            nonlocal probe_called
            probe_called = True
            return True, 1.0, "ok"

    pool = ModelPoolManager(settings, db, transport=GuardTransport(settings))
    assert settings.model_pool_path.exists()
    raw_disk = settings.model_pool_path.read_text(encoding="utf-8")
    assert secret not in raw_disk
    assert '"key_present"' not in raw_disk
    assert "OPENAI_API_KEY" in raw_disk

    cfg = pool.get_config()
    gpt4o = next(e for e in cfg.entries if e.model_id == "openai_gpt4o")
    assert gpt4o.key_present is True
    claude = next(e for e in cfg.entries if e.model_id == "anthropic_claude_sonnet")
    assert claude.key_present is False

    # Dynamic key removal immediately reflects in get_config()
    monkeypatch.delenv("OPENAI_API_KEY")
    cfg2 = pool.get_config()
    gpt4o2 = next(e for e in cfg2.entries if e.model_id == "openai_gpt4o")
    assert gpt4o2.key_present is False

    # Reloading existing config must NEVER auto-probe network endpoints
    _ = ModelPoolManager(settings, db, transport=GuardTransport(settings))
    assert probe_called is False


# ---------------------------------------------------------------------------
# 2. Provider change resets default base_url & api_key_env; no cross-provider fallback
# ---------------------------------------------------------------------------


def test_provider_change_resets_defaults_and_respects_custom_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-only")
    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)

    # Change provider without custom flags -> resets base_url & api_key_env
    updated = pool.upsert_entry(
        ModelEntry(
            model_id="openai_gpt4o",
            display_name="Switched to Anthropic",
            provider="anthropic",
            family="anthropic",
            transport="http",
            model_name="claude-sonnet-4-20250514",
            base_url="https://api.openai.com/v1",
            api_key_env="OPENAI_API_KEY",
            custom_base_url=False,
            custom_api_key_env=False,
        )
    )
    entry = next(e for e in updated.entries if e.model_id == "openai_gpt4o")
    assert entry.base_url == "https://api.anthropic.com/v1"
    assert entry.api_key_env == "ANTHROPIC_API_KEY"
    # MUST NOT fall back to OPENAI_API_KEY
    assert entry.key_present is False

    # Change provider WITH custom flags -> preserves custom overrides
    updated2 = pool.upsert_entry(
        ModelEntry(
            model_id="openai_gpt4o",
            display_name="Custom Proxy DeepSeek",
            provider="deepseek",
            family="deepseek",
            transport="http",
            model_name="deepseek-chat",
            base_url="https://my-proxy.example.com/v1",
            api_key_env="MY_DS_KEY",
            custom_base_url=True,
            custom_api_key_env=True,
        )
    )
    entry2 = next(e for e in updated2.entries if e.model_id == "openai_gpt4o")
    assert entry2.base_url == "https://my-proxy.example.com/v1"
    assert entry2.api_key_env == "MY_DS_KEY"

    # New custom_openai entry never silently defaults to OPENAI_API_KEY
    updated3 = pool.upsert_entry(
        ModelEntry(
            model_id="my_custom",
            display_name="Custom OpenAI",
            provider="custom_openai",
            family="custom",
            transport="http",
            model_name="my-model",
            base_url="https://custom.example.com/v1",
            custom_base_url=True,
        )
    )
    custom_entry = next(e for e in updated3.entries if e.model_id == "my_custom")
    assert custom_entry.api_key_env == "CUSTOM_OPENAI_API_KEY"
    assert custom_entry.key_present is False


# ---------------------------------------------------------------------------
# 3. Routing strategies, cross-family warning, delete, scan & calibration
# ---------------------------------------------------------------------------


def test_routing_strategies_and_cross_family_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "k1")
    monkeypatch.setenv("GEMINI_API_KEY", "k2")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k3")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "k4")

    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)

    # Default balanced_cross_family is isolated
    cfg0 = pool.get_config()
    assert cfg0.cross_family_isolated is True
    assert cfg0.cross_family_warning == ""

    # quality_first stays cross-family isolated
    cfg_q = pool.apply_strategy("quality_first")
    assert cfg_q.strategy == "quality_first"
    assert cfg_q.cross_family_isolated is True

    # fast_budget picks high-speed models
    cfg_f = pool.apply_strategy("fast_budget")
    assert cfg_f.strategy == "fast_budget"
    assert cfg_f.slots.fast_utility in {"openai_gpt4o_mini", "gemini_2_5_flash"}

    # single_model disables cross-family isolation with clear Chinese warning
    cfg_s = pool.apply_strategy("single_model", single_model_id="openai_gpt4o")
    assert cfg_s.strategy == "single_model"
    assert cfg_s.cross_family_isolated is False
    assert "单模型" in cfg_s.cross_family_warning
    assert cfg_s.slots.architect == "openai_gpt4o"
    assert cfg_s.slots.independent_qa == "openai_gpt4o"

    # Two distinct model IDs in the same family are independent reviewers.
    cfg_same_family = pool.update_pool(
        ModelPoolUpdateRequest(
            strategy="balanced_cross_family",
            slots=SlotBindings(
                architect="anthropic_claude_sonnet",
                creative_review="gemini_2_5_flash",
                system_code="openai_gpt4o",
                content_design="deepseek_chat",
                independent_qa="openai_gpt4o_mini",
                fast_utility="gemini_2_5_flash",
            ),
        )
    )
    assert cfg_same_family.cross_family_isolated is True
    assert cfg_same_family.cross_family_warning == ""

    # Binding the same model ID to production and independent QA is not independent.
    cfg_same_id = pool.update_pool(
        ModelPoolUpdateRequest(
            strategy="balanced_cross_family",
            slots=SlotBindings(
                architect="anthropic_claude_sonnet",
                creative_review="gemini_2_5_flash",
                system_code="openai_gpt4o",
                content_design="deepseek_chat",
                independent_qa="openai_gpt4o",
                fast_utility="gemini_2_5_flash",
            ),
        )
    )
    assert cfg_same_id.cross_family_isolated is False
    assert "独立审校" in cfg_same_id.cross_family_warning
    assert "openai_gpt4o" in cfg_same_id.cross_family_warning

    # The mode label alone does not make distinct model IDs non-independent.
    cfg_labelled = pool.update_pool(
        ModelPoolUpdateRequest(
            strategy="single_model",
            slots=SlotBindings(
                architect="openai_gpt4o",
                creative_review="openai_gpt4o",
                system_code="openai_gpt4o",
                content_design="openai_gpt4o",
                independent_qa="openai_gpt4o_mini",
                fast_utility="openai_gpt4o",
            ),
        )
    )
    assert cfg_labelled.cross_family_isolated is True
    assert cfg_labelled.cross_family_warning == ""

    # Calibration default without samples
    assert pool.get_slot_calibration("system_code") == (1.0, 0.15)
    db.record_model_stat(model_id="openai_gpt4o", slot="system_code", latency_sec=36.0, first_pass=True)
    db.record_model_stat(model_id="openai_gpt4o", slot="system_code", latency_sec=36.0, first_pass=False)
    lat_f, rew_f = pool.get_slot_calibration("system_code")
    assert lat_f == pytest.approx(2.0, rel=0.05)
    assert rew_f > 0.5

    # Delete clears bound slots
    deleted = pool.delete_entry("openai_gpt4o")
    assert deleted.deleted is True
    assert deleted.pool.slots.system_code == ""


def test_scan_available_discovers_local_and_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    monkeypatch.setenv("OPENAI_API_KEY", "oa-key")
    monkeypatch.setattr("app.llm.pool.shutil.which", lambda name: f"/usr/bin/{name}" if name == "claude" else None)

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "http://127.0.0.1:11434/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5-coder:7b"}]})
        if str(request.url) == "http://127.0.0.1:1234/v1/models":
            return httpx.Response(200, json={"data": [{"id": "llama-3-local"}]})
        return httpx.Response(404)

    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db, scan_http_transport=httpx.MockTransport(handler))
    res = asyncio.run(pool.scan_available())
    assert "deepseek_chat" in res.discovered_ids
    assert "ollama_local" in res.discovered_ids
    assert "lmstudio_local" in res.discovered_ids
    assert "cli_local_agent" in res.discovered_ids
    ollama = next(e for e in res.pool.entries if e.model_id == "ollama_local")
    assert ollama.enabled is True
    assert ollama.model_name == "qwen2.5-coder:7b"


# ---------------------------------------------------------------------------
# 4. Loopback proxy bypass & keyless local cold-start timeout
# ---------------------------------------------------------------------------


def test_loopback_proxy_bypass_and_local_keyless_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    assert is_loopback_url("http://127.0.0.1:11434/v1") is True
    assert is_loopback_url("http://localhost:1234/v1") is True
    assert is_loopback_url("http://[::1]:11434/api/tags") is True
    assert is_loopback_url("https://api.openai.com/v1") is False

    settings, db, _ = _make_env(tmp_path)
    recorded: list[tuple[str, bool, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # Local keyless request must NOT send Authorization header
        assert "authorization" not in {k.lower() for k in request.headers.keys()}
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": "hello local"}}]},
        )

    class SpyTransport(LLMTransport):
        def _make_client(self, url: str, timeout_sec: float) -> httpx.AsyncClient:
            client = super()._make_client(url, timeout_sec)
            recorded.append((url, client._trust_env, timeout_sec))
            return client

    transport = SpyTransport(settings, http_transport=httpx.MockTransport(handler))
    ollama = ModelEntry(
        model_id="ollama_test",
        display_name="Ollama Test",
        provider="ollama",
        family="ollama",
        model_name="qwen2.5-coder:7b",
        base_url="http://127.0.0.1:11434/v1",
        api_key_env="",
        timeout_sec=30.0,
    )
    resp = asyncio.run(transport.complete(ollama, "sys", "hi"))
    assert resp.text == "hello local"
    assert recorded[0][1] is False  # trust_env=False bypassed system proxy
    assert recorded[0][2] >= 180.0  # relaxed cold-start timeout

    # Remote cloud URL keeps trust_env=True
    remote_client = transport._make_client("https://api.openai.com/v1/chat/completions", 60.0)
    assert remote_client._trust_env is True
    asyncio.run(remote_client.aclose())


# ---------------------------------------------------------------------------
# 5. Per-(provider, base_url, model) 400 downgrade cache & head+tail error summary
# ---------------------------------------------------------------------------


def test_http_400_downgrade_cache_and_multi_vendor_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "an-key")

    settings, db, _ = _make_env(tmp_path)
    sent_payloads: list[dict[str, Any]] = []
    sent_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_urls.append(str(request.url))
        body = json.loads(request.content.decode("utf-8"))
        sent_payloads.append(body)
        url = str(request.url)

        if url.endswith("/chat/completions"):
            if "max_tokens" in body:
                return httpx.Response(
                    400,
                    json={"error": {"message": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens'."}},
                )
            if "response_format" in body:
                return httpx.Response(400, json={"error": {"message": "response_format is not supported"}})
            if "reasoning_effort" in body:
                return httpx.Response(400, json={"error": {"message": "unknown field reasoning_effort"}})
            if "stream_options" in body:
                return httpx.Response(400, json={"error": {"message": "stream_options not supported"}})
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": '{"title":"ok","score":8}'}}]},
            )
        if ":streamGenerateContent" in url:
            assert request.headers.get("x-goog-api-key") == "gm-key"
            assert request.url.params["alt"] == "sse"
            return httpx.Response(
                200,
                json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "gemini-ok"}]}}]},
            )
        if url.endswith("/messages"):
            assert request.headers.get("x-api-key") == "an-key"
            return httpx.Response(
                200,
                json={"stop_reason": "end_turn", "content": [{"type": "text", "text": "anthropic-ok"}]},
            )
        return httpx.Response(404)

    transport = LLMTransport(settings, http_transport=httpx.MockTransport(handler))
    oa = ModelEntry(
        model_id="oa_new",
        display_name="OpenAI New",
        provider="openai",
        family="openai",
        model_name="o4-mini",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    )
    res = asyncio.run(
        transport.complete(
            oa,
            "sys",
            "usr",
            json_mode=True,
            reasoning_effort="medium",
            stream_options={"include_usage": True},
        )
    )
    assert '"title":"ok"' in res.text
    flags = transport.get_downgrade_flags(oa)
    assert flags.use_max_completion_tokens is True
    assert flags.disable_response_format is True
    assert flags.disable_reasoning_effort is True
    assert flags.disable_stream_options is True

    # Subsequent call uses cached flags directly on the first request!
    before = len(sent_payloads)
    asyncio.run(transport.complete(oa, "sys", "usr2", json_mode=True, reasoning_effort="medium"))
    assert len(sent_payloads) == before + 1
    assert "max_completion_tokens" in sent_payloads[-1]
    assert "response_format" not in sent_payloads[-1]
    assert "reasoning_effort" not in sent_payloads[-1]

    # Gemini & Anthropic endpoints
    gem = ModelEntry(
        model_id="g",
        display_name="G",
        provider="gemini",
        family="gemini",
        model_name="gemini-2.5-pro",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key_env="GEMINI_API_KEY",
    )
    assert asyncio.run(transport.complete(gem, "sys", "hi")).text == "gemini-ok"

    anth = ModelEntry(
        model_id="a",
        display_name="A",
        provider="anthropic",
        family="anthropic",
        model_name="claude-sonnet-4-20250514",
        base_url="https://api.anthropic.com/v1",
        api_key_env="ANTHROPIC_API_KEY",
    )
    assert asyncio.run(transport.complete(anth, "sys", "hi")).text == "anthropic-ok"


# ---------------------------------------------------------------------------
# 6. HTTP 200 empty body & mid-stream error retry WITHOUT wasting format repair
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "base_url", "first", "last"),
    [
        ("openai", "https://api.example.test/v1",
         {"choices": [{"delta": {"content": "he"}}]},
         {"choices": [{"delta": {"content": "llo"}, "finish_reason": "stop"}]}),
        ("custom_openai", "http://127.0.0.1:8123/v1",
         {"choices": [{"delta": {"content": "he"}}]},
         {"choices": [{"delta": {"content": "llo"}, "finish_reason": "stop"}]}),
        ("gemini", "https://api.example.test/v1beta",
         {"candidates": [{"content": {"parts": [{"text": "he"}]}}]},
         {"candidates": [{"content": {"parts": [{"text": "llo"}]}, "finishReason": "STOP"}]}),
        ("anthropic", "https://api.example.test/v1",
         {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "he"}},
         {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "llo"}}),
    ],
)
async def test_http_transport_consumes_frames_before_provider_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: Any,
    base_url: str, first: dict[str, Any], last: dict[str, Any],
) -> None:
    settings, _, _ = _make_env(tmp_path)
    monkeypatch.setenv("TEST_STREAM_KEY", "test-only")
    first_observed = asyncio.Event()
    release_last = asyncio.Event()
    closed = asyncio.Event()

    class ProviderStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield f"data: {json.dumps(first)}\n\n".encode()
            await release_last.wait()
            yield f"data: {json.dumps(last)}\n\n".encode()
            if provider == "anthropic":
                yield b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
                yield b'data: {"type":"message_stop"}\n\n'

        async def aclose(self):
            closed.set()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if provider == "gemini":
            assert request.url.params["alt"] == "sse"
            assert request.headers["x-goog-api-key"] == "test-only"
        else:
            assert body["stream"] is True
            if provider == "openai":
                assert request.headers["Authorization"] == "Bearer test-only"
            if provider == "custom_openai":
                assert "Authorization" not in request.headers
            if provider == "anthropic":
                assert request.headers["x-api-key"] == "test-only"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ProviderStream())

    transport = LLMTransport(settings, http_transport=httpx.MockTransport(handler))
    entry = ModelEntry(
        model_id="stream-fixture", display_name="Fixture", provider=provider, family=provider,
        model_name="fixture", base_url=base_url,
        api_key_env="" if provider == "custom_openai" else "TEST_STREAM_KEY",
    )
    task = asyncio.create_task(
        transport.complete(entry, "sys", "prompt", on_progress=lambda _: first_observed.set())
    )
    try:
        await asyncio.wait_for(first_observed.wait(), timeout=2)
        assert not task.done()
        assert not closed.is_set()
        release_last.set()
        result = await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert result.text == "hello"
    assert result.raw_meta["streamed"] is True
    assert result.raw_meta["chunks"] == 2
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("has_output", [False, True])
async def test_stream_watchdog_distinguishes_first_output_from_idle(
    tmp_path: Path, has_output: bool,
) -> None:
    settings, _, _ = _make_env(tmp_path)
    closed = asyncio.Event()

    class StalledStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            if has_output:
                yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            while True:
                yield b": heartbeat\n\n"
                await asyncio.sleep(0.1)

        async def aclose(self):
            closed.set()

    transport = LLMTransport(settings, http_transport=httpx.MockTransport(
        lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=StalledStream())
    ))
    entry = ModelEntry(
        model_id="stall-fixture", display_name="Fixture", provider="custom_openai",
        family="fixture", model_name="fixture", base_url="http://127.0.0.1:8123/v1",
        timeout_sec=5, first_output_timeout_sec=1, stream_idle_timeout_sec=1,
    )
    with pytest.raises(TransportError) as exc_info:
        await transport.complete(entry, "sys", "prompt")
    assert exc_info.value.kind == ("stream_idle_timeout" if has_output else "first_output_timeout")
    assert exc_info.value.partial_response is has_output
    assert closed.is_set()


@pytest.mark.asyncio
async def test_streaming_capability_downgrade_is_scoped_to_an_endpoint(tmp_path: Path) -> None:
    settings, _, _ = _make_env(tmp_path)
    requests: list[tuple[int | None, bool]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        stream = json.loads(request.content)["stream"]
        requests.append((request.url.port, stream))
        if request.url.port == 8101 and stream:
            return httpx.Response(400, json={"error": {"message": "streaming not supported"}})
        return httpx.Response(
            200, json={"choices": [{"finish_reason": "stop", "message": {"content": "ok"}}]},
        )

    transport = LLMTransport(settings, http_transport=httpx.MockTransport(handler))
    entry = ModelEntry(
        model_id="fixture", display_name="Fixture", provider="custom_openai", family="fixture",
        model_name="fixture", base_url="http://127.0.0.1:8101/v1",
    )
    assert (await transport.complete(entry, "sys", "prompt")).text == "ok"
    assert (await transport.complete(entry, "sys", "prompt")).text == "ok"
    other = entry.model_copy(update={"base_url": "http://127.0.0.1:8102/v1"})
    assert (await transport.complete(other, "sys", "prompt")).text == "ok"
    assert requests == [(8101, True), (8101, False), (8101, False), (8102, True)]


def test_empty_200_and_midstream_error_do_not_waste_format_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    settings, db, bus = _make_env(tmp_path)
    _create_project(db)
    pool = ModelPoolManager(settings, db)
    pool.apply_strategy("single_model", single_model_id="anthropic_claude_sonnet")

    # Also test transport parsing directly for mid-stream JSON error frame
    def sse_handler(request: httpx.Request) -> httpx.Response:
        sse = 'data: {"choices":[{"delta":{"content":"part"}}]}\n\ndata: {"error":{"message":"upstream crash"}}\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=sse)

    sse_transport = LLMTransport(settings, http_transport=httpx.MockTransport(sse_handler))
    dummy_entry = pool.resolve_slot_model("architect")
    assert dummy_entry is not None
    with pytest.raises(EmptyBodyRetryableError) as interrupted:
        asyncio.run(sse_transport.complete(dummy_entry, "sys", "hi"))
    assert interrupted.value.partial_response is True

    # LLMClient retries transport twice on EmptyBodyRetryableError and spends ZERO format repairs
    calls = 0

    class FlakyEmptyTransport(LLMTransport):
        async def complete(self, entry: ModelEntry, system_prompt: str, user_prompt: str, **kwargs: Any) -> LLMResponse:
            nonlocal calls
            calls += 1
            if calls <= 2:
                raise EmptyBodyRetryableError("HTTP 200 empty body")
            return LLMResponse(text='{"title":"幸存者","score":9}', finish_reason="stop", latency_sec=0.2)

    client = LLMClient(settings, pool, db, bus, transport=FlakyEmptyTransport(settings))
    parsed, meta = asyncio.run(
        client.invoke_structured("architect", SampleSchema, "sys", "usr", project_id="proj_test")
    )
    assert parsed.title == "幸存者"
    assert calls == 3
    assert meta["transport_retries"] == 2
    assert meta["repair_rounds"] == 0


# ---------------------------------------------------------------------------
# 7. JSON fence extraction & bounded format repair
# ---------------------------------------------------------------------------


def test_extract_json_and_format_repair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")

    raw = '好的，以下是结果：\n```json\n{"title": "星际卡牌 {v2}", "score": 7}\n```\n希望满意！'
    extracted = extract_json_payload(raw)
    assert json.loads(extracted) == {"title": "星际卡牌 {v2}", "score": 7}

    settings, db, bus = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)
    pool.apply_strategy("single_model", single_model_id="anthropic_claude_sonnet")

    prompts_seen: list[str] = []
    attempt = 0

    class RepairTransport(LLMTransport):
        async def complete(self, entry: ModelEntry, system_prompt: str, user_prompt: str, **kwargs: Any) -> LLMResponse:
            nonlocal attempt
            attempt += 1
            prompts_seen.append(user_prompt)
            if attempt == 1:
                return LLMResponse(text='{"title": "x", "score": 99}', finish_reason="stop", latency_sec=0.1)
            return LLMResponse(text='```json\n{"title": "合格作品", "score": 8}\n```', finish_reason="stop", latency_sec=0.1)

    client = LLMClient(settings, pool, db, bus, transport=RepairTransport(settings))
    parsed, meta = asyncio.run(client.invoke_structured("architect", SampleSchema, "sys", "generate"))
    assert parsed.title == "合格作品"
    assert parsed.score == 8
    assert meta["repair_rounds"] == 1
    assert meta["first_pass"] is False
    assert "纠偏" in prompts_seen[1]
    assert "score" in prompts_seen[1]


# ---------------------------------------------------------------------------
# 8. Cooldown -> probe -> hot-switch (HTTP <-> CLI), SSE event, stats & exhausted error
# ---------------------------------------------------------------------------


def test_auto_fallback_is_request_local_and_manual_switch_persists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")
    # Fake CLI binary presence on PATH for cross-transport fallback
    monkeypatch.setattr("app.llm.pool.shutil.which", lambda name: f"/fake/{name}" if name == "claude" else None)

    settings, db, bus = _make_env(tmp_path)
    _create_project(db, "proj_switch")
    pool = ModelPoolManager(settings, db)
    # Keep only deepseek_chat (HTTP) and cli_local_agent (CLI) enabled for deterministic test
    pool.update_pool(
        ModelPoolUpdateRequest(
            slots=SlotBindings(
                architect="deepseek_chat",
                creative_review="deepseek_chat",
                system_code="deepseek_chat",
                content_design="deepseek_chat",
                independent_qa="qa_other",
                fast_utility="deepseek_chat",
            ),
            entries=[
                ModelEntry(
                    model_id="deepseek_chat",
                    display_name="DeepSeek HTTP",
                    provider="deepseek",
                    family="deepseek",
                    transport="http",
                    model_name="deepseek-chat",
                    base_url="https://api.deepseek.com/v1",
                    api_key_env="DEEPSEEK_API_KEY",
                    enabled=True,
                    capabilities=["system_code", "independent_qa"],
                ),
                ModelEntry(
                    model_id="cli_local_agent",
                    display_name="Local CLI Backup",
                    provider="cli",
                    family="cli",
                    transport="cli",
                    model_name="claude",
                    cli_command="claude",
                    cli_args=["-p"],
                    enabled=True,
                    capabilities=["system_code", "independent_qa"],
                ),
                ModelEntry(
                    model_id="qa_other",
                    display_name="QA Other Family",
                    provider="openai",
                    family="qwen",
                    transport="http",
                    model_name="qwen-qa",
                    base_url="https://api.openai.com/v1",
                    api_key_env="OPENAI_API_KEY",
                    enabled=True,
                    capabilities=["independent_qa"],
                ),
            ],
        )
    )

    events_order: list[str] = []

    class SwitchTransport(LLMTransport):
        async def probe_entry(self, entry: ModelEntry) -> tuple[bool, float, str]:
            events_order.append(f"probe:{entry.model_id}")
            return True, 12.5, "CLI 就绪"

        async def complete(self, entry: ModelEntry, system_prompt: str, user_prompt: str, **kwargs: Any) -> LLMResponse:
            events_order.append(f"call:{entry.model_id}")
            if entry.model_id == "deepseek_chat":
                raise TruncationError("输出长度截断")
            return LLMResponse(text='{"title":"CLI接管成功","score":10}', finish_reason="stop", latency_sec=0.35)

    client = LLMClient(settings, pool, db, bus, transport=SwitchTransport(settings))
    parsed, meta = asyncio.run(
        client.invoke_structured(
            "system_code",
            SampleSchema,
            "sys",
            "build",
            project_id="proj_switch",
        )
    )
    assert parsed.title == "CLI接管成功"
    assert meta["transport"] == "cli"
    assert meta["switched_from"] == "deepseek_chat"
    assert meta["switch_count"] == 1
    # Automatic failover is request-local: it never rewrites the slot binding.
    assert events_order == [
        "call:deepseek_chat",
        "probe:cli_local_agent",
        "call:cli_local_agent",
    ]
    assert meta["fallback_used"] is True
    assert meta["request_model_id"] == "cli_local_agent"
    assert meta["configured_slot_model_id"] == "deepseek_chat"
    assert meta["binding_changed"] is False
    assert pool.get_config().slots.system_code == "deepseek_chat"
    assert ModelPoolManager(settings, db).get_config().slots.system_code == "deepseek_chat"
    # Fallback is observable as a request-local event, not a model_switch.
    evts = db.list_events("proj_switch")
    fallback_evts = [e for e in evts if e["kind"] == "model_fallback"]
    assert len(fallback_evts) == 1
    assert not [e for e in evts if e["kind"] == "model_switch"]
    assert fallback_evts[0]["payload"]["to_model_id"] == "cli_local_agent"
    assert fallback_evts[0]["payload"]["to_transport"] == "cli"
    assert fallback_evts[0]["payload"]["configured_model_id"] == "deepseek_chat"
    assert fallback_evts[0]["payload"]["scope"] == "request_only"
    assert fallback_evts[0]["payload"]["binding_changed"] is False
    assert fallback_evts[0]["payload"]["reason"] == "auto_fallback_request_only"
    # Stats recorded
    stats = pool.get_stats()
    assert any(s.model_id == "cli_local_agent" and s.slot == "system_code" for s in stats)
    assert any(s.model_id == "deepseek_chat" and s.slot == "system_code" and s.first_pass_rate == 0.0 for s in stats)

    # Now exhaust ALL models -> must raise explicit WorkbenchError("MODEL_TRUNCATED") with NO fake fallback
    class AllTruncateTransport(LLMTransport):
        async def probe_entry(self, entry: ModelEntry) -> tuple[bool, float, str]:
            return False, 5.0, "不可用"

        async def complete(self, entry: ModelEntry, system_prompt: str, user_prompt: str, **kwargs: Any) -> LLMResponse:
            raise TruncationError("思考超过上限")

    # Reload the configured primary after its process-local cooldown.
    pool2 = ModelPoolManager(settings, db)
    exhausted_client = LLMClient(settings, pool2, db, bus, transport=AllTruncateTransport(settings))
    with pytest.raises(WorkbenchError) as exc_info:
        asyncio.run(exhausted_client.invoke_structured("system_code", SampleSchema, "sys", "build"))
    assert exc_info.value.envelope.code == "MODEL_TRUNCATED"

    # Manual probe_and_switch_slot for global modal retry button
    class RecoverTransport(LLMTransport):
        async def probe_entry(self, entry: ModelEntry) -> tuple[bool, float, str]:
            return (entry.model_id == "deepseek_chat"), 8.0, "恢复"

    pool3 = ModelPoolManager(settings, db)
    recover_client = LLMClient(settings, pool3, db, bus, transport=RecoverTransport(settings))
    ok, switched_id, msg = asyncio.run(
        recover_client.probe_and_switch_slot("system_code", project_id="proj_switch")
    )
    assert ok is True
    assert switched_id == "deepseek_chat"
    assert pool3.get_config().slots.system_code == "deepseek_chat"
    assert "恢复" in msg or "就绪" in msg


# ---------------------------------------------------------------------------
# 9. CLI stdin pipe & truncation detection & head+tail error body summary
# ---------------------------------------------------------------------------


def test_cli_stdin_pipe_and_truncation_and_error_summary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    settings, _, _ = _make_env(tmp_path)
    transport = LLMTransport(settings)

    # CLI receives long prompt via stdin (never in argv)
    cli_entry = ModelEntry(
        model_id="cli_echo",
        display_name="CLI Python Echo",
        provider="cli",
        family="cli",
        transport="cli",
        model_name="python",
        cli_command=sys.executable,
        cli_args=["-c", "import sys; data=sys.stdin.read(); print('OK:' + str(len(data)))"],
        enabled=True,
    )
    long_prompt = "游策" * 10000
    resp = asyncio.run(transport.complete(cli_entry, "SYS", long_prompt))
    assert resp.text.startswith("OK:")
    assert int(resp.text.split(":", 1)[1]) > 15000

    # Reasoning char cap & finish_reason=length raise TruncationError
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oa")
    def trunc_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if "reasoning_test" in body["messages"][-1]["content"]:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "stop", "message": {"content": "ok", "reasoning_content": "r" * 200}}]},
            )
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": "half"}}]},
        )

    t_http = LLMTransport(settings, http_transport=httpx.MockTransport(trunc_handler))
    oa = ModelEntry(
        model_id="oa_t",
        display_name="OA",
        provider="openai",
        family="openai",
        model_name="gpt-4o",
        base_url="https://api.openai.com/v1",
        api_key_env="OPENAI_API_KEY",
    )
    with pytest.raises(TruncationError):
        asyncio.run(t_http.complete(oa, "sys", "length_test"))
    with pytest.raises(TruncationError):
        asyncio.run(t_http.complete(oa, "sys", "reasoning_test"))

    # Head+tail error body summary
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="HEAD_MARKER " + ("x" * 1000) + " TAIL_MARKER")

    t_err = LLMTransport(settings, http_transport=httpx.MockTransport(err_handler))
    with pytest.raises(TransportError) as err_info:
        asyncio.run(t_err.complete(oa, "sys", "hi"))
    assert "HEAD_MARKER" in err_info.value.message
    assert "TAIL_MARKER" in err_info.value.message


# ---------------------------------------------------------------------------
# 10. Magpie (3425 / 8045) discovery, custom endpoints and real CLI probes
# ---------------------------------------------------------------------------


def test_scan_discovers_magpie_3425_and_custom_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr("app.llm.pool.shutil.which", lambda name: None)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://127.0.0.1:3425/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": f"auto/model-{i}"} for i in range(12)]},
            )
        if url == "http://127.0.0.1:8045/v1/models":
            raise httpx.ConnectError("refused", request=request)
        if url == "http://127.0.0.1:11434/api/tags":
            raise httpx.ConnectError("refused", request=request)
        if url == "http://127.0.0.1:1234/v1/models":
            raise httpx.ConnectError("refused", request=request)
        if url == "http://proxy.example.test/v1/models":
            return httpx.Response(200, json={"data": [{"id": "kimi-k3"}]})
        return httpx.Response(404)

    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db, scan_http_transport=httpx.MockTransport(handler))
    res = asyncio.run(pool.scan_available())

    magpie_sources = [s for s in res.sources if s.source_id == "gateway:magpie"]
    assert len(magpie_sources) == 1
    assert magpie_sources[0].online is True
    assert magpie_sources[0].model_count == 12
    assert magpie_sources[0].endpoint == "http://127.0.0.1:3425/v1"

    magpie_entries = [e for e in res.pool.entries if e.origin == "discovered" and e.model_id.startswith("magpie_")]
    assert len(magpie_entries) == 12
    assert sum(1 for e in magpie_entries if e.enabled) == 8
    assert all(e.base_url == "http://127.0.0.1:3425/v1" for e in magpie_entries)
    assert all(e.api_key_env == "" for e in magpie_entries)

    res2 = asyncio.run(
        pool.scan_available(
            ModelScanRequest(
                custom_endpoints=["http://proxy.example.test"],
                allow_cli=False,
            )
        )
    )
    custom_sources = [s for s in res2.sources if s.online and s.endpoint == "http://proxy.example.test/v1"]
    assert custom_sources and custom_sources[0].model_count == 1
    custom_entry = next(e for e in res2.pool.entries if e.model_name == "kimi-k3" and e.base_url == "http://proxy.example.test/v1")
    assert custom_entry.model_name == "kimi-k3"
    assert "http://proxy.example.test/v1" in res2.pool.custom_endpoints


def test_cli_deep_probe_actually_invokes_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    _clear_provider_keys(monkeypatch)
    settings, _, _ = _make_env(tmp_path)
    transport = LLMTransport(settings)

    ok_entry = ModelEntry(
        model_id="cli_ok",
        display_name="CLI OK",
        provider="cli",
        family="cli",
        transport="cli",
        model_name=sys.executable,
        cli_command=sys.executable,
        cli_args=["-c", "import sys; sys.stdin.read(); print('OK')"],
        enabled=True,
        timeout_sec=20.0,
    )
    ok, latency_ms, message = asyncio.run(transport.probe_entry(ok_entry, deep_probe=True))
    assert ok is True
    assert "OK" in message or "实测通过" in message
    assert latency_ms >= 0

    fail_entry = ModelEntry(
        model_id="cli_fail",
        display_name="CLI Not Logged In",
        provider="cli",
        family="cli",
        transport="cli",
        model_name=sys.executable,
        cli_command=sys.executable,
        cli_args=["-c", "import sys; sys.stdin.read(); print('Please run /login', file=sys.stderr); sys.exit(1)"],
        enabled=True,
        timeout_sec=20.0,
    )
    ok2, _, message2 = asyncio.run(transport.probe_entry(fail_entry, deep_probe=True))
    assert ok2 is False
    assert "login" in message2.lower() or "实测失败" in message2

    # Version-only probe remains available for fast pre-checks.
    ok3, _, message3 = asyncio.run(transport.probe_entry(fail_entry, deep_probe=False))
    assert ok3 is True
    assert "检验通过" in message3


def test_probe_reasoning_length_truncation_counts_as_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    settings, _, _ = _make_env(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]},
        )

    transport = LLMTransport(settings, http_transport=httpx.MockTransport(handler))
    entry = ModelEntry(
        model_id="magpie_reasoner",
        display_name="Magpie Reasoner",
        provider="custom_openai",
        family="magpie",
        model_name="auto/reasoner",
        base_url="http://127.0.0.1:3425/v1",
        api_key_env="",
        enabled=True,
    )
    ok, _, message = asyncio.run(transport.probe_entry(entry, deep_probe=True))
    assert ok is True
    assert "连通" in message or "可达" in message


def test_auto_strategy_distributes_distinct_usable_models_across_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setattr("app.llm.pool.shutil.which", lambda name: None)
    model_ids = [
        "auto/deepseek-v4.1-flash",
        "auto/mimo-v2.6-flash",
        "auto/kimi-k3",
        "auto/minimax-m4",
        "auto/mimo-v2.6-pro",
        "auto/qwen3.8-max",
        "auto/qwen3.8-flash",
        "auto/step-5",
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://127.0.0.1:3425/v1/models":
            return httpx.Response(200, json={"data": [{"id": mid} for mid in model_ids]})
        raise httpx.ConnectError("refused", request=request)

    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db, scan_http_transport=httpx.MockTransport(handler))
    res = asyncio.run(pool.scan_available())
    assert sum(1 for e in res.pool.entries if e.model_id.startswith("magpie_") and e.enabled) == 8

    cfg = pool.apply_strategy("balanced_cross_family")
    bound = [cfg.slots.architect, cfg.slots.creative_review, cfg.slots.system_code, cfg.slots.content_design, cfg.slots.independent_qa, cfg.slots.fast_utility]
    assert all(bound), "所有岗位都应绑定可用模型"
    assert len(set(bound)) == 6, f"六个岗位应尽量分配不同模型，实际: {bound}"
    assert all(b.startswith("magpie_") for b in bound)
    assert cfg.cross_family_isolated is True
    # Independence is by model ID: same-family IDs are still distinct models.
    assert cfg.slots.independent_qa not in {cfg.slots.system_code, cfg.slots.content_design}


def test_list_fast_flash_models_prioritizes_flash_models_over_heavy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "sk-g")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-o")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-a")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-d")

    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)
    pool.update_pool(
        ModelPoolUpdateRequest(
            entries=[
                ModelEntry(
                    model_id="gemini_flash",
                    display_name="Gemini 2.5 Flash",
                    provider="gemini",
                    family="gemini",
                    model_name="gemini-2.5-flash",
                    api_key_env="GEMINI_API_KEY",
                    enabled=True,
                    quality_tier=4,
                    speed_tier=5,
                ),
                ModelEntry(
                    model_id="gemini_flash_lite",
                    display_name="Gemini 2.0 Flash Lite",
                    provider="gemini",
                    family="gemini",
                    model_name="gemini-2.0-flash-lite",
                    api_key_env="GEMINI_API_KEY",
                    enabled=True,
                    quality_tier=3,
                    speed_tier=5,
                ),
                ModelEntry(
                    model_id="openai_mini",
                    display_name="GPT-4o Mini",
                    provider="openai",
                    family="openai",
                    model_name="gpt-4o-mini",
                    api_key_env="OPENAI_API_KEY",
                    enabled=True,
                    quality_tier=4,
                    speed_tier=5,
                ),
                ModelEntry(
                    model_id="claude_opus",
                    display_name="Claude Opus Heavy",
                    provider="anthropic",
                    family="anthropic",
                    model_name="claude-opus-4",
                    api_key_env="ANTHROPIC_API_KEY",
                    enabled=True,
                    quality_tier=5,
                    speed_tier=2,
                ),
                ModelEntry(
                    model_id="deepseek_reasoner",
                    display_name="DeepSeek Reasoner",
                    provider="deepseek",
                    family="deepseek",
                    model_name="deepseek-reasoner",
                    api_key_env="DEEPSEEK_API_KEY",
                    enabled=True,
                    quality_tier=5,
                    speed_tier=2,
                ),
            ]
        )
    )

    flash_list = pool.list_fast_flash_models("creative_review", max_models=6)
    ids = [e.model_id for e in flash_list]
    assert set(ids) == {"gemini_flash", "gemini_flash_lite", "openai_mini"}
    assert "claude_opus" not in ids
    assert "deepseek_reasoner" not in ids
    # Distinct same-family model IDs both remain eligible; no family dedup.
    assert len({e.model_id for e in flash_list}) == len(flash_list)
    assert {"gemini_flash", "gemini_flash_lite"}.issubset({e.model_id for e in flash_list})

    # balanced_cross_family should also assign Flash models to creative_review and fast_utility
    cfg = pool.apply_strategy("balanced_cross_family")
    assert cfg.slots.creative_review in {"gemini_flash", "gemini_flash_lite", "openai_mini"}
    assert cfg.slots.fast_utility in {"gemini_flash", "gemini_flash_lite", "openai_mini"}


def test_identity_guard_excludes_qa_model_id_from_producer_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-d")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-o")
    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)
    pool.update_pool(
        ModelPoolUpdateRequest(
            strategy="balanced_cross_family",
            slots=SlotBindings(
                architect="ds_main",
                creative_review="ds_main",
                system_code="ds_main",
                content_design="ds_main",
                independent_qa="qa_qwen",
                fast_utility="ds_main",
                image_gen="",
            ),
            entries=[
                ModelEntry(
                    model_id="ds_main",
                    display_name="DeepSeek Flash",
                    provider="deepseek",
                    family="deepseek",
                    model_name="deepseek-chat",
                    api_key_env="DEEPSEEK_API_KEY",
                    enabled=True,
                    quality_tier=4,
                    speed_tier=5,
                    capabilities=[
                        "architect", "creative_review", "system_code",
                        "content_design", "fast_utility",
                    ],
                    last_probe_ok=True,
                ),
                ModelEntry(
                    model_id="qa_qwen",
                    display_name="Qwen QA",
                    provider="openai",
                    family="qwen",
                    model_name="qwen-flash",
                    api_key_env="OPENAI_API_KEY",
                    enabled=True,
                    quality_tier=4,
                    speed_tier=5,
                    # Simulates a model added from the UI with every capability
                    # tag enabled; backend identity guard must still exclude
                    # it from producer pools.
                    capabilities=[
                        "architect", "creative_review", "system_code",
                        "content_design", "independent_qa", "fast_utility",
                    ],
                    last_probe_ok=True,
                ),
            ],
        )
    )
    cfg = pool.get_config()
    assert cfg.cross_family_isolated is True
    flash = [e.model_id for e in pool.list_fast_flash_models("creative_review", 6)]
    assert "ds_main" in flash and "qa_qwen" not in flash
    fallbacks = [
        e.model_id
        for e in pool.list_fallback_candidates("content_design", {"ds_main"})
    ]
    assert "qa_qwen" not in fallbacks


def test_fallback_ranks_explicit_avoid_model_ids_last_even_with_same_family(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-d")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-o")
    settings, db, _ = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)
    pool.update_pool(
        ModelPoolUpdateRequest(
            slots=SlotBindings(
                system_code="glm_air",
                content_design="glm_air",
                independent_qa="kimi_primary",
                architect="glm_air",
                creative_review="glm_air",
                fast_utility="glm_air",
            ),
            entries=[
                ModelEntry(
                    model_id="kimi_primary", display_name="Kimi Primary",
                    provider="openai", family="moonshot", model_name="kimi-k3",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["independent_qa"],
                ),
                ModelEntry(
                    model_id="glm_air", display_name="GLM Air",
                    provider="openai", family="zhipu", model_name="glm-5.3-flash",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["system_code", "content_design", "independent_qa"],
                ),
                ModelEntry(
                    model_id="glm_pro", display_name="GLM Pro",
                    provider="openai", family="zhipu", model_name="glm-5.3",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["independent_qa"],
                ),
            ],
        )
    )
    candidates = pool.list_fallback_candidates(
        "independent_qa",
        exclude_ids={"kimi_primary"},
        avoid_model_ids={"glm_air"},
    )
    ids = [e.model_id for e in candidates]
    assert ids == ["glm_pro", "glm_air"]


def test_qa_fallback_avoids_actual_producer_model_id_without_family_exclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_provider_keys(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-o")
    settings, db, bus = _make_env(tmp_path)
    pool = ModelPoolManager(settings, db)
    pool.update_pool(
        ModelPoolUpdateRequest(
            slots=SlotBindings(
                system_code="glm_air",
                content_design="glm_air",
                independent_qa="qa_primary",
                architect="glm_air",
                creative_review="glm_air",
                fast_utility="glm_air",
            ),
            entries=[
                ModelEntry(
                    model_id="qa_primary", display_name="QA Primary",
                    provider="openai", family="moonshot", model_name="kimi-k3",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["independent_qa"],
                ),
                ModelEntry(
                    model_id="glm_air", display_name="GLM Air",
                    provider="openai", family="zhipu", model_name="glm-5.3-flash",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["system_code", "content_design", "independent_qa"],
                ),
                ModelEntry(
                    model_id="glm_pro", display_name="GLM Pro",
                    provider="openai", family="zhipu", model_name="glm-5.3",
                    api_key_env="OPENAI_API_KEY", enabled=True,
                    capabilities=["independent_qa"],
                ),
            ],
        )
    )
    called: list[str] = []

    class QaFallbackTransport(LLMTransport):
        async def complete(
            self, entry: ModelEntry, system_prompt: str, user_prompt: str, **kwargs: Any
        ) -> LLMResponse:
            called.append(entry.model_id)
            if entry.model_id == "qa_primary":
                raise TruncationError("QA 主模型输出截断")
            return LLMResponse(
                text='{"title":"同级不同模型","score":9}', finish_reason="stop", latency_sec=0.2
            )

    client = LLMClient(settings, pool, db, bus, transport=QaFallbackTransport(settings))
    parsed, meta = asyncio.run(
        client.invoke_structured(
            "independent_qa",
            SampleSchema,
            "sys",
            "review",
            avoid_model_ids={"glm_air"},
        )
    )
    assert parsed.title == "同级不同模型"
    assert meta["model_id"] == "glm_pro"
    assert called[0] == "qa_primary"
    assert called[1:] and set(called[1:]) == {"glm_pro"}  # probe + actual generation
    assert "glm_air" not in called
