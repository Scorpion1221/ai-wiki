"""Tests for `aiwiki.service.__main__` keep-alive configuration."""
from __future__ import annotations

import inspect
import sys
import types

import pytest

from aiwiki.service import __main__ as service_main


def test_service_main_sets_keep_alive_default_120(monkeypatch) -> None:
    calls: list[tuple[tuple, dict]] = []
    fake_uvicorn = types.SimpleNamespace(run=lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.delenv("AIWIKI_HOST", raising=False)
    monkeypatch.delenv("AIWIKI_PORT", raising=False)
    monkeypatch.delenv("AIWIKI_KEEP_ALIVE_S", raising=False)

    service_main.main()

    assert len(calls) == 1
    args, kwargs = calls[0]
    assert args == ("aiwiki.service.app:app",)
    assert kwargs == {
        "host": "127.0.0.1",
        "port": 8787,
        "log_level": "warning",
        "timeout_keep_alive": 120,
    }
    assert service_main.DEFAULT_KEEP_ALIVE_S == 120
    assert service_main.DEFAULT_KEEP_ALIVE_S > 90  # must exceed cloudflared default 90s idle pool


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", 120),
        ("   ", 120),
        ("1", 1),
        ("95", 95),
        (" 180 ", 180),
        ("86400", 86400),
    ],
)
def test_service_main_honors_env_override_and_blank_fallback(monkeypatch, raw: str, expected: int) -> None:
    calls: list[dict] = []
    fake_uvicorn = types.SimpleNamespace(run=lambda *a, **kw: calls.append(kw))
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setenv("AIWIKI_HOST", "0.0.0.0")
    monkeypatch.setenv("AIWIKI_PORT", "8788")
    monkeypatch.setenv("AIWIKI_KEEP_ALIVE_S", raw)

    service_main.main()

    assert len(calls) == 1
    assert calls[0]["host"] == "0.0.0.0"
    assert calls[0]["port"] == 8788
    assert calls[0]["timeout_keep_alive"] == expected


@pytest.mark.parametrize("raw", ["0", "-1", "-120", "abc", "12.5", "86401", "999999999999"])
def test_service_main_rejects_invalid_keep_alive_env(monkeypatch, raw: str) -> None:
    calls: list[dict] = []
    fake_uvicorn = types.SimpleNamespace(run=lambda *a, **kw: calls.append(kw))
    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setenv("AIWIKI_KEEP_ALIVE_S", raw)

    with pytest.raises(ValueError, match="AIWIKI_KEEP_ALIVE_S"):
        service_main.main()

    assert calls == []


def test_uvicorn_accepts_default_keep_alive_config() -> None:
    uvicorn = pytest.importorskip("uvicorn")
    sig = inspect.signature(uvicorn.run)
    assert "timeout_keep_alive" in sig.parameters
    cfg = uvicorn.Config("aiwiki.service.app:app", host="127.0.0.1", port=0,
                         timeout_keep_alive=service_main.DEFAULT_KEEP_ALIVE_S)
    assert cfg.timeout_keep_alive == 120
