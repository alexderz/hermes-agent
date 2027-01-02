"""DER-1041 login-recovery error surface (Recovery Card lane).

A turn result tagged with ``login_recovery`` (a pinned Antigravity login failed)
must become an explicit operator choice — wait/renew or choose another model —
never a default sign-in, API-key or billing card. Untagged results keep their
existing surface byte-for-byte.
"""

import json

import pytest

from agent.error_surface import build_error_surface_from_result


def _tagged(reason="weekly", label="Account A", **extra):
    result = {
        "error": f"login_unavailable:{reason}",
        "failure_reason": "rate_limit",
        "failure_retryable": False,
        "login_recovery": {"reason": reason, "label": label},
    }
    result.update(extra)
    return result


def test_signed_out_login_never_offers_default_sign_in_or_api_key():
    result = _tagged(reason="signed_out", failure_reason="auth")
    surface = build_error_surface_from_result(result, provider="agy", model="gemini-4-neon")
    assert surface["code"] == "login_unavailable"
    assert surface["layer"] == "auth"
    assert surface["retryable"] is False
    assert surface["login_recovery"] == {"reason": "signed_out", "label": "Account A"}
    assert surface["provider"] == "agy"
    assert surface["model"] == "gemini-4-neon"
    assert "resets_at" not in surface
    assert "auth_kind" not in surface
    assert "api_key_env" not in surface
    assert "billing_url" not in surface


def test_quota_reason_keeps_known_reset_and_is_never_retryable():
    result = _tagged(reason="weekly", failure_resets_at=1_900_000_000, failure_retryable=True)
    surface = build_error_surface_from_result(result, provider="agy", model="gemini-4-neon")
    assert surface["code"] == "login_unavailable"
    assert surface["layer"] == "provider"
    assert surface["retryable"] is False
    assert surface["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    assert surface["resets_at"] == 1_900_000_000.0
    assert "auth_kind" not in surface


@pytest.mark.parametrize("reason", ["weekly", "5h", "quota"])
def test_each_limit_reason_passes_through_without_reset(reason):
    surface = build_error_surface_from_result(_tagged(reason=reason), provider="agy", model="m")
    assert surface["login_recovery"] == {"reason": reason, "label": "Account A"}
    assert "resets_at" not in surface
    assert surface["retryable"] is False


@pytest.mark.parametrize("reason", ["missing", "unknown"])
def test_missing_and_unknown_stay_untagged_by_auth_details(reason):
    surface = build_error_surface_from_result(
        _tagged(reason=reason, failure_reason="host_error"), provider="agy", model="m"
    )
    assert surface["login_recovery"] == {"reason": reason, "label": "Account A"}
    assert "auth_kind" not in surface
    assert "api_key_env" not in surface
    assert "resets_at" not in surface


def test_label_is_sanitized_display_only():
    raw = "  Account\n\tA  "
    surface = build_error_surface_from_result(_tagged(reason="quota", label=raw), provider="agy", model="m")
    assert surface["login_recovery"]["label"] == "Account A"

    long_label = "A" * 120
    surface = build_error_surface_from_result(
        _tagged(reason="quota", label=long_label), provider="agy", model="m"
    )
    assert len(surface["login_recovery"]["label"]) <= 60

    for unsafe in ["me@example.com", "/home/me/.gemini", "C:\\Users\\me", "https://example.com"]:
        surface = build_error_surface_from_result(
            _tagged(reason="signed_out", label=unsafe), provider="agy", model="m"
        )
        assert "label" not in surface["login_recovery"]


def test_invalid_reason_collapses_to_unknown_and_bad_reset_is_ignored():
    surface = build_error_surface_from_result(
        _tagged(reason="moon_phase", failure_resets_at=True), provider="agy", model="m"
    )
    assert surface["login_recovery"]["reason"] == "unknown"
    assert "resets_at" not in surface

    surface = build_error_surface_from_result(
        _tagged(reason="5h", failure_resets_at=float("nan")), provider="agy", model="m"
    )
    assert "resets_at" not in surface


def test_tool_activity_blocks_replay_but_keeps_reset_display():
    result = _tagged(reason="weekly", failure_resets_at=1_900_000_000, tools_may_have_run=True)
    surface = build_error_surface_from_result(result, provider="agy", model="m")
    assert surface["retryable"] is False
    assert surface["tools_may_have_run"] is True
    assert surface["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    # The reset stays readable on the card; the client suppresses every retry action.
    assert surface["resets_at"] == 1_900_000_000.0


def test_untagged_results_keep_their_existing_cards():
    auth = build_error_surface_from_result(
        {"error": "HTTP 401: bad token", "failure_reason": "auth", "failure_retryable": False},
        provider="anthropic", model="claude-sonnet-5",
    )
    assert auth["code"] == "auth"
    assert auth["layer"] == "auth"
    assert "login_recovery" not in auth

    rate = build_error_surface_from_result(
        {"error": "HTTP 429: slow down", "failure_reason": "rate_limit", "failure_retryable": True,
         "failure_resets_at": 1_900_000_000},
        provider="openai", model="gpt-6",
    )
    assert rate["code"] == "rate_limit"
    assert rate["retryable"] is True
    assert rate["resets_at"] == 1_900_000_000.0
    assert "login_recovery" not in rate

    # Non-tagged tool evidence still drops the retry hint.
    rate_tools = build_error_surface_from_result(
        {"error": "HTTP 429: slow down", "failure_reason": "rate_limit", "failure_retryable": True,
         "failure_resets_at": 1_900_000_000, "tools_may_have_run": True},
        provider="openai", model="gpt-6",
    )
    assert rate_tools["retryable"] is False
    assert "resets_at" not in rate_tools


def test_non_dict_login_recovery_is_ignored():
    result = {"error": "boom", "failure_reason": "rate_limit", "failure_retryable": True,
              "login_recovery": "signed_out"}
    surface = build_error_surface_from_result(result, provider="openai", model="m")
    assert surface["code"] == "rate_limit"
    assert "login_recovery" not in surface


def test_wire_surface_round_trips_through_json():
    surface = build_error_surface_from_result(
        _tagged(reason="weekly", failure_resets_at=1_900_000_000), provider="agy", model="gemini-4-neon"
    )
    wire = json.loads(json.dumps(surface))
    assert wire == surface
    assert wire["login_recovery"] == {"reason": "weekly", "label": "Account A"}
