"""DER-1041: a pinned-login failure must survive the gateway's real turn projection.

The authority TurnRunner projects a run_conversation result through an explicit key
whitelist (``gateway/run_turn_runner.py`` ``_FAILURE_DESCRIPTOR_KEYS``) before
``completion_payload`` builds the ``error_surface``. A tagged ``login_recovery``
must arrive intact (sanitized, no unknown fields) so the Webapp/Desktop card
offers wait/renew or choose-model instead of a default sign-in / blind retry.
"""

import json

import pytest

from gateway.config import Platform
from tests.gateway.test_authority_turn_error_surface import _authority_turn, _complete

_AGY = {"provider": "agy", "model": "gemini-4-neon"}
_RESET = 1900000000.0


def _tagged(reason="weekly", **extra):
    failure = {
        "error": f"login_unavailable:{reason}",
        "failure_reason": "rate_limit",
        "failure_retryable": False,
        "login_recovery": {"reason": reason, "label": "Account A"},
    }
    failure.update(extra)
    return failure


def _surface(failure, identity=_AGY):
    return _complete(*_authority_turn(Platform.LOCAL, failure, identity=identity))


def test_tagged_login_failure_survives_the_gateway_projection():
    complete = _surface(_tagged("weekly", failure_resets_at=_RESET))
    surface = complete["error_surface"]
    assert complete["status"] == "error"
    assert surface["code"] == "login_unavailable"
    assert surface["layer"] == "provider"
    assert surface["retryable"] is False
    assert surface["resets_at"] == _RESET
    assert surface["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    assert (surface["provider"], surface["model"]) == ("agy", "gemini-4-neon")
    assert "auth_kind" not in surface and "api_key_env" not in surface


def test_signed_out_login_projection_never_offers_default_sign_in():
    failure = _tagged("signed_out", failure_reason="auth")
    surface = _surface(failure)["error_surface"]
    assert (surface["code"], surface["layer"], surface["retryable"]) == ("login_unavailable", "auth", False)
    assert surface["login_recovery"] == {"reason": "signed_out", "label": "Account A"}
    assert "resets_at" not in surface
    assert "auth_kind" not in surface and "api_key_env" not in surface


def test_projection_never_forwards_unknown_or_private_recovery_fields():
    failure = _tagged(
        "weekly",
        failure_resets_at=_RESET,
        login_recovery={
            "reason": "weekly",
            "label": "Account A",
            "gemini_dir": "/home/someone/.gemini/account-a",
            "email": "someone@example.com",
            "root_id": "deadbeef",
        },
        raw_cli_output="⚠ Individual quota reached — private CLI text",
        login_root_id="deadbeef",
    )
    complete = _surface(failure)
    surface = complete["error_surface"]
    assert surface["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    blob = json.dumps(complete, default=str)
    for leaked in ("/home/someone", "someone@example.com", "deadbeef", "private CLI text", "raw_cli_output"):
        assert leaked not in blob


def test_unsafe_label_and_bad_reset_are_dropped_through_the_projection():
    failure = _tagged(
        "weekly",
        failure_resets_at=True,
        login_recovery={"reason": "weekly", "label": "  me@example.com\n/secret  "},
    )
    surface = _surface(failure)["error_surface"]
    assert surface["login_recovery"] == {"reason": "weekly"}
    assert "resets_at" not in surface

    nan_surface = _surface(_tagged("5h", failure_resets_at=float("nan")))["error_surface"]
    assert nan_surface["login_recovery"] == {"reason": "5h", "label": "Account A"}
    assert "resets_at" not in nan_surface

    unknown = _surface(_tagged("moon_phase"))["error_surface"]
    assert unknown["login_recovery"]["reason"] == "unknown"


def test_tool_activity_blocks_blind_replay_but_keeps_reset_display():
    failure = _tagged("quota", failure_resets_at=_RESET, tools_may_have_run=True)
    surface = _surface(failure)["error_surface"]
    assert surface["code"] == "login_unavailable"
    assert surface["retryable"] is False
    assert surface["tools_may_have_run"] is True
    assert surface["resets_at"] == _RESET
    assert surface["login_recovery"] == {"reason": "quota", "label": "Account A"}


def test_projected_payload_validates_against_the_message_complete_contract():
    from tui_gateway.contracts.registry import EVENTS

    complete = _surface(_tagged("weekly", failure_resets_at=_RESET))
    EVENTS["message.complete"].payload.model_validate(
        {k: v for k, v in complete.items() if k not in ("content", "admission_id", "outcome")}
    )
    assert complete["error_surface"]["login_recovery"]["label"] == "Account A"


@pytest.mark.parametrize("reason", ["auth", "rate_limit"])
def test_untagged_provider_failures_keep_their_existing_projected_cards(reason):
    failure = {
        "error": "HTTP 401: invalid api key" if reason == "auth" else "HTTP 429: slow down",
        "failure_reason": reason,
        "failure_retryable": reason == "rate_limit",
        "failure_resets_at": _RESET,
    }
    surface = _surface(
        failure, identity={"provider": "openrouter", "model": "anthropic/claude-sonnet-4"}
    )["error_surface"]
    assert surface["code"] == reason
    assert "login_recovery" not in surface
    if reason == "rate_limit":
        assert (surface["retryable"], surface["resets_at"]) == (True, _RESET)
    else:
        assert (surface["layer"], surface["auth_kind"], surface["api_key_env"]) == (
            "auth",
            "api_key",
            "OPENROUTER_API_KEY",
        )
