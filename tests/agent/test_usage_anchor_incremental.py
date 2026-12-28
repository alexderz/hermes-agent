"""Incremental prefix fingerprints must match a full hash and must not false-hit."""
import hashlib
import json

from agent.compaction import context_accounting as usage_anchor
from agent.compaction.context_accounting import _priced_prefix_fingerprint, message_fingerprint


def _full_prefix_fingerprint(messages, base_count):
    """The pre-cache algorithm: serialize and hash every priced message."""
    if base_count <= 0 or len(messages) < base_count:
        return None
    fps = []
    for msg in messages[:base_count]:
        fp = message_fingerprint(msg)
        if not fp:
            return None
        role = msg.get("role") if isinstance(msg, dict) else None
        fps.append((role, fp))
    raw = json.dumps(fps, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def test_prefix_fingerprint_matches_full_hash_on_complex_messages():
    messages = [
        {"role": "user", "content": "plain"},
        {"role": "user", "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "x"}}]},
        {"role": "assistant", "content": "ok", "tool_calls": [{"id": "call_1", "function": {"name": "read", "arguments": "{\"p\": 1}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "content": "file", "api_content": "file-api"},
        {"role": "assistant", "content": None, "reasoning": "hidden"},
    ]
    assert _priced_prefix_fingerprint(messages, len(messages)) == _full_prefix_fingerprint(messages, len(messages))
    assert _priced_prefix_fingerprint(messages, 3) == _full_prefix_fingerprint(messages, 3)


def test_middle_replacement_and_inplace_mutation_invalidate_prefix():
    messages = [
        {"role": "user", "content": "keep-me"},
        {"role": "assistant", "content": "stable-tail"},
        {"role": "user", "content": "later"},
    ]
    original = _priced_prefix_fingerprint(messages, 3)
    replaced = [dict(messages[0]), messages[1], messages[2]]
    replaced[0]["content"] = "rewritten"
    assert _priced_prefix_fingerprint(replaced, 3) != original

    messages[0]["content"] = "mutated-in-place"
    assert _priced_prefix_fingerprint(messages, 3) != original
    messages[0]["content"] = "keep-me"
    assert _priced_prefix_fingerprint(messages, 3) == original

    messages[1]["tool_calls"] = [{"id": "call_9", "function": {"name": "a", "arguments": "{}"}}]
    with_calls = _priced_prefix_fingerprint(messages, 3)
    assert with_calls != original
    messages[1]["tool_calls"][0]["function"]["name"] = "b"
    assert _priced_prefix_fingerprint(messages, 3) != with_calls
    assert _priced_prefix_fingerprint(messages, 3) == _full_prefix_fingerprint(messages, 3)


def test_append_does_not_reserialize_unchanged_prefix(monkeypatch):
    payloads = []
    real_dumps = usage_anchor.json.dumps

    def spy(obj, *args, **kwargs):
        if isinstance(obj, dict):
            payloads.append(obj.get("content"))
        return real_dumps(obj, *args, **kwargs)

    monkeypatch.setattr(usage_anchor.json, "dumps", spy)
    messages = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    first = _priced_prefix_fingerprint(messages, 2)
    payloads.clear()
    messages.append({"role": "user", "content": "c"})
    second = _priced_prefix_fingerprint(messages, 3)
    assert payloads == ["c"]
    assert first == _full_prefix_fingerprint(messages[:2], 2)
    assert second == _full_prefix_fingerprint(messages, 3)
    payloads.clear()
    assert _priced_prefix_fingerprint(messages, 3) == second
    assert payloads == []
