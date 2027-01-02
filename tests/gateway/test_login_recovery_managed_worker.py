"""DER-1041: a tagged login failure survives a managed-worker turn.

Worker side ``result_frame`` -> JSON frame boundary (``encode_frame`` / ``read_frame``)
-> owner ``accept_result`` -> owner ``completion_payload`` error surface.
Only ``reason`` and ``label`` may cross; tool-activity safeguards and untagged
legacy cards stay exactly as before.
"""

import io
import json

import pytest

from agent.managed_worker import accept_result, encode_frame, read_frame, result_frame
from gateway.config import Platform
from tests.gateway.test_authority_turn_error_surface import _complete

_RESET = 1900000000.0
_AGY = {"provider": "agy", "model": "gemini-4-neon"}


def _worker_roundtrip(raw):
    """Real serialization boundary: worker receipt -> JSON line -> owner acceptance."""
    frame = result_frame(raw)
    wire = read_frame(io.BytesIO(encode_frame({"type": "result", "result": frame})))
    accepted, usage = accept_result(wire["result"])
    return frame, wire, _complete("", {"result": {**accepted, "local_viewer": True}, "usage": usage})


def _tagged(reason="weekly", **extra):
    raw = {
        "final_response": "",
        "failed": True,
        "completed": False,
        "partial": True,
        **_AGY,
        "messages": [],
        "error": f"login_unavailable:{reason}",
        "failure_reason": "rate_limit",
        "failure_retryable": False,
        "login_recovery": {"reason": reason, "label": "Account A"},
    }
    raw.update(extra)
    return raw


def test_managed_worker_turn_keeps_login_recovery_through_the_frame_boundary():
    frame, wire, complete = _worker_roundtrip(
        _tagged("weekly", failure_resets_at=_RESET)
    )
    assert frame["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    assert wire["result"]["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    surface = complete["error_surface"]
    assert complete["status"] == "error"
    assert surface["code"] == "login_unavailable"
    assert surface["layer"] == "provider"
    assert surface["retryable"] is False
    assert surface["resets_at"] == _RESET
    assert surface["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    assert (surface["provider"], surface["model"]) == ("agy", "gemini-4-neon")
    assert "auth_kind" not in surface and "api_key_env" not in surface


def test_managed_worker_signed_out_never_offers_default_sign_in():
    _, _, complete = _worker_roundtrip(_tagged("signed_out", failure_reason="auth"))
    surface = complete["error_surface"]
    assert (surface["code"], surface["layer"], surface["retryable"]) == ("login_unavailable", "auth", False)
    assert surface["login_recovery"] == {"reason": "signed_out", "label": "Account A"}
    assert "resets_at" not in surface
    assert "auth_kind" not in surface and "api_key_env" not in surface


def test_frame_retains_only_reason_and_label_and_drops_private_fields():
    raw = _tagged(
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
    frame, wire, complete = _worker_roundtrip(raw)
    assert frame["login_recovery"] == {"reason": "weekly", "label": "Account A"}
    blob = json.dumps(wire, default=str) + json.dumps(complete, default=str)
    for leaked in ("/home/someone", "someone@example.com", "deadbeef", "private CLI text",
                   "raw_cli_output", "gemini_dir"):
        assert leaked not in blob
    assert complete["error_surface"]["login_recovery"] == {"reason": "weekly", "label": "Account A"}


def test_owner_rejects_unexpected_recovery_keys_in_a_worker_frame():
    with pytest.raises(ValueError):
        accept_result({
            "final_response": "",
            "login_recovery": {"reason": "weekly", "label": "Account A", "email": "someone@example.com"},
        })


def test_unsafe_label_and_bad_reset_are_dropped_through_the_worker_path():
    raw = _tagged(
        "weekly",
        failure_resets_at=True,
        login_recovery={"reason": "weekly", "label": "  me@example.com\n/secret  "},
    )
    _, _, complete = _worker_roundtrip(raw)
    surface = complete["error_surface"]
    assert surface["login_recovery"] == {"reason": "weekly"}
    assert "resets_at" not in surface

    _, _, unknown = _worker_roundtrip(_tagged("moon_phase"))
    assert unknown["error_surface"]["login_recovery"]["reason"] == "unknown"
    assert "resets_at" not in unknown["error_surface"]

    # A non-finite reset cannot cross the frame boundary at all (encode_frame refuses NaN);
    # the surface also ignores it defensively.
    nan_frame = result_frame(_tagged("5h", failure_resets_at=float("nan")))
    with pytest.raises(ValueError):
        encode_frame({"type": "result", "result": nan_frame})


def test_managed_worker_tool_activity_blocks_blind_replay_but_keeps_reset_display():
    _, _, complete = _worker_roundtrip(
        _tagged("quota", failure_resets_at=_RESET, tools_may_have_run=True)
    )
    surface = complete["error_surface"]
    assert surface["code"] == "login_unavailable"
    assert surface["retryable"] is False
    assert surface["tools_may_have_run"] is True
    assert surface["resets_at"] == _RESET
    assert surface["login_recovery"] == {"reason": "quota", "label": "Account A"}


@pytest.mark.parametrize("reason", ["auth", "rate_limit"])
def test_untagged_managed_worker_failures_keep_their_existing_cards(reason):
    raw = {
        "final_response": "",
        "failed": True,
        "completed": False,
        "provider": "openrouter",
        "model": "anthropic/claude-sonnet-4",
        "messages": [],
        "error": "HTTP 401: invalid api key" if reason == "auth" else "HTTP 429: slow down",
        "failure_reason": reason,
        "failure_retryable": reason == "rate_limit",
        "failure_resets_at": _RESET,
    }
    frame, _, complete = _worker_roundtrip(raw)
    assert "login_recovery" not in frame
    surface = complete["error_surface"]
    assert surface["code"] == reason
    assert "login_recovery" not in surface
    if reason == "rate_limit":
        assert (surface["retryable"], surface["resets_at"]) == (True, _RESET)
    else:
        assert (surface["layer"], surface["auth_kind"], surface["api_key_env"]) == (
            "auth", "api_key", "OPENROUTER_API_KEY",
        )
