"""Public model-management command scenarios."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_zai_plan_fallback_keeps_ordinary_glm_credentials():
    from familia.model_settings import ModelSettingsError, apply_slot, resolve_slot

    raw = {"agents": {"defaults": {"provider": "zhipu", "model": "glm-5.3"}},
           "providers": {"zhipu": {"apiKey": "test-regular-key"}}}
    options = {"slot": "fallback", "provider": "zai_coding_plan", "model": "zai_coding_plan/glm-5.3-flash"}
    with pytest.raises(ModelSettingsError, match="Coding Plan API key"):
        apply_slot(raw, **options)
    assert resolve_slot(raw, "fallback") is None
    apply_slot(raw, api_key="test-plan-key", **options)
    assert resolve_slot(raw, "main")["api_key"] == "test-regular-key"
    fallback = resolve_slot(raw, "fallback")
    assert fallback["api_key"] == "test-plan-key"
    assert fallback["api_base"] == "https://api.z.ai/api/coding/paas/v4"


async def test_zai_plan_saved_slot_sends_probe_and_chat_to_subscription(tmp_path, monkeypatch, capsys):
    import io
    import sys

    import httpx
    from openai import DefaultAsyncHttpxClient
    from nanobot.config.schema import Config
    from nanobot.providers.factory import make_provider

    from familia.cli import graph_admin

    # OpenAI SDK 2 uses httpx; SDK 3 uses httpx2. Intercept the SDK's actual
    # transport so this check never needs provider credentials or the network.
    if issubclass(DefaultAsyncHttpxClient, httpx.AsyncClient):
        sdk_http = httpx
    else:
        import httpx2 as sdk_http

    path = tmp_path / "config.json"
    paid_api = {"apiKey": "test-regular-key", "apiBase": "https://example.test/v1"}
    path.write_text(json.dumps({"providers": {"zhipu": paid_api, "zaiCodingPlan": {}}}))
    monkeypatch.setenv("FAMILIA_CONFIG_FILE", str(path))
    monkeypatch.setenv("FAMILIA_AUDIT_FILE", str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"api_key": "test-plan-key"})))
    model = "zai_coding_plan/glm-5.4"
    assert graph_admin.main(["agents", "set", "main", "--provider", "zai_coding_plan",
                             "--model", model, "--request-stdin"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
    raw = json.loads(path.read_text())
    assert raw["providers"]["zhipu"] == paid_api
    assert "zai_coding_plan" not in raw["providers"]
    calls = []

    def reply(request, response_type):
        calls.append((str(request.url), request.headers["Authorization"], json.loads(request.content)["model"]))
        return response_type(200, json={
            "id": "test", "object": "chat.completion", "created": 1, "model": "glm-5.4",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })

    async def async_reply(_transport, request):
        return reply(request, sdk_http.Response)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, req: reply(req, httpx.Response))
    monkeypatch.setattr(sdk_http.AsyncHTTPTransport, "handle_async_request", async_reply)
    assert graph_admin.main(["agents", "test", "main"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
    provider = make_provider(Config.model_validate(raw))
    result = await provider.chat([{"role": "user", "content": "hello"}], model=model)
    assert result.content == "ok"
    assert calls == [("https://api.z.ai/api/coding/paas/v4/chat/completions",
                      "Bearer test-plan-key", "glm-5.4")] * 2


def test_agents_get_and_set_follow_active_named_profile(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from familia.cli import graph_admin

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {
                    "defaults": {
                        "model": "openai/direct-old",
                        "provider": "openai",
                        "modelPreset": "fast",
                        "fallback_models": ["safe"],
                        "unknownFamiliaField": {"keep": True},
                    }
                },
                "modelPresets": {
                    "fast": {
                        "model": "anthropic/fast",
                        "provider": "anthropic",
                        "max_tokens": 1234,
                        "context_window_tokens": 4321,
                        "temperature": 0.2,
                    },
                    "safe": {
                        "model": "openai/safe",
                        "provider": "openai",
                    },
                },
                "providers": {
                    "openai": {"api_key": "synthetic-key", "extra_body": {"keep": True}},
                    "anthropic": {"api_key": "synthetic-anthropic"},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAMILIA_CONFIG_FILE", str(config_path))

    assert graph_admin.main(["agents", "get", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["main"]["model"] == "anthropic/fast"
    assert shown["main"]["provider"] == "anthropic"
    assert shown["main"]["source"] == "preset"
    assert shown["main"]["profile"] == "fast"
    assert shown["main"]["api_key"] == "***opic"
    assert shown["fallback"]["model"] == "openai/safe"

    assert graph_admin.main(
        [
            "agents",
            "set",
            "main",
            "--model",
            "openai/new",
            "--provider",
            "openai",
        ]
    ) == 0
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    defaults = raw["agents"]["defaults"]
    assert "modelPreset" not in defaults
    assert "model_preset" not in defaults
    assert defaults["model"] == "openai/new"
    assert defaults["max_tokens"] == 1234
    assert defaults["context_window_tokens"] == 4321
    assert defaults["temperature"] == 0.2
    assert defaults["fallback_models"] == ["safe"]
    assert defaults["unknownFamiliaField"] == {"keep": True}
    assert raw["modelPresets"]["fast"]["model"] == "anthropic/fast"
    assert raw["providers"]["openai"]["extra_body"] == {"keep": True}


def test_agents_get_uses_nanobot_provider_and_native_chain(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from familia.cli import graph_admin

    config_path = tmp_path / "config.json"
    original = {
        "agents": {
            "defaults": {
                "model": "deepseek-v4-pro",
                "provider": "auto",
                "fallback_models": [
                    {"model": "openai/first", "provider": "openai"},
                    {"model": "openai/second", "provider": "openai"},
                ],
            },
            "familia_fallback": {
                "model": "openai/legacy",
                "provider": "openai",
            },
        },
        "providers": {
            "novita": {"api_key": "novita-key"},
            "openai": {"api_key": "openai-key"},
        },
    }
    config_path.write_text(json.dumps(original), encoding="utf-8")
    monkeypatch.setenv("FAMILIA_CONFIG_FILE", str(config_path))

    assert graph_admin.main(["agents", "get", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["main"]["provider"] == "novita"
    assert shown["main"]["api_base"] == "https://api.novita.ai/openai"
    assert shown["fallback_source"] == "native"
    assert shown["fallback_chain"][1]["model"] == "openai/second"
    assert shown["legacy_fallback_key"] == "familia_fallback"
    assert shown["legacy_fallback"]["model"] == "openai/legacy"
    assert shown["legacy_fallback"]["source"] == "legacy"
    assert shown["legacy_fallback_conflict"] is True

    assert graph_admin.main(
        [
            "agents",
            "set",
            "main",
            "--model",
            "openai/new",
            "--provider",
            "openai",
        ]
    ) == 0
    after_main = json.loads(config_path.read_text(encoding="utf-8"))
    assert "familia_fallback" in after_main["agents"]
    assert after_main["agents"]["defaults"]["fallback_models"][1]["model"] == "openai/second"

    conflict = after_main
    conflict["providers"]["openai"]["extra_body"] = {"model": "openai/other"}
    config_path.write_text(json.dumps(conflict), encoding="utf-8")
    assert graph_admin.main(
        [
            "agents",
            "set",
            "main",
            "--model",
            "openai/newer",
            "--provider",
            "openai",
        ]
    ) == 2
    assert "extra_body.model" in capsys.readouterr().err
    assert json.loads(config_path.read_text(encoding="utf-8"))["agents"]["defaults"]["model"] == "openai/new"


def test_agents_get_preserves_codex_oauth_provider_fields(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    from familia.cli import graph_admin

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "agents": {
                    "defaults": {
                        "model": "openai-codex/gpt-5",
                        "provider": "auto",
                    }
                },
                "providers": {
                    "openai_codex": {
                        "proxy": "http://proxy",
                        "extra_body": {
                            "model": "openai-codex/gpt-5",
                            "keep": "oauth",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAMILIA_CONFIG_FILE", str(config_path))

    assert graph_admin.main(["agents", "get", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["main"]["provider"] == "openai_codex"
    assert shown["main"]["provider_model_override"] == "openai-codex/gpt-5"

    assert graph_admin.main(
        [
            "agents",
            "set",
            "main",
            "--model",
            "openai-codex/gpt-5",
            "--provider",
            "openai_codex",
        ]
    ) == 0
    assert json.loads(config_path.read_text(encoding="utf-8"))["providers"]["openai_codex"] == {
        "proxy": "http://proxy",
        "extra_body": {"model": "openai-codex/gpt-5", "keep": "oauth"},
    }
    capsys.readouterr()


def test_apply_slot_rotates_camel_case_provider_credentials() -> None:
    from nanobot.config.schema import Config

    from familia.model_settings import apply_slot

    raw = {
        "agents": {"defaults": {"model": "openai/old", "provider": "openai"}},
        "providers": {
            "openai": {"apiKey": "synthetic-old", "apiBase": "https://old.example/v1"}
        },
    }

    apply_slot(
        raw,
        slot="main",
        model="openai/new",
        provider="openai",
        api_key="synthetic-new",
        api_base="https://new.example/v1",
    )

    assert raw["providers"]["openai"] == {
        "apiKey": "synthetic-new",
        "apiBase": "https://new.example/v1",
    }
    openai = Config.model_validate(raw).providers.openai
    assert openai.api_key == "synthetic-new"
    assert openai.api_base == "https://new.example/v1"
