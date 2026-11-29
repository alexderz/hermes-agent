"""Model route parser and validator for the T3 Code delegated-loop provider.

Supports both 4-part explicit-host routes and 3-part local shorthand routes:
- ``t3/<host>/<provider>/<model>`` (or ``<host>/<provider>/<model>``)
- ``t3/<provider>/<model>`` (or ``<provider>/<model>``), defaulting host to
  ``local_host_alias`` and preserving ``/`` inside provider-native model IDs
  (for example ``cheaperinference/deepseek-v4.1-flash-1017``).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

__all__ = [
    "DEFAULT_KNOWN_PROVIDERS",
    "HOST_ALIAS_RE",
    "PROVIDER_NAME_RE",
    "T3ModelRoute",
    "T3RouteError",
    "parse_t3_model_route",
]

DEFAULT_KNOWN_PROVIDERS: frozenset[str] = frozenset({
    "antigravity",
    "claude",
    "codex",
    "grok",
    "omp",
    "opencode",
})

# Lowercase DNS-label-style alias (also safe as a token filename stem).
HOST_ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
PROVIDER_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_CONTROL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


class T3RouteError(ValueError):
    """Raised when a T3 model route string is malformed or references an unknown host/provider."""


@dataclass(frozen=True)
class T3ModelRoute:
    """Parsed, validated T3 model route."""

    host: str
    provider: str
    instance_id: str
    model: str
    raw: str


def _validate_host_alias(host: str, *, label: str = "host") -> str:
    if not isinstance(host, str) or not HOST_ALIAS_RE.fullmatch(host):
        raise T3RouteError(
            f"Invalid T3 {label} alias {host!r}: must match {HOST_ALIAS_RE.pattern}"
        )
    return host


def _validate_model_id(model: str, raw: str) -> str:
    if not model or _CONTROL_OR_WS_RE.search(model):
        raise T3RouteError(f"Invalid T3 model ID in route {raw!r}: model must be non-empty without whitespace")
    return model


def parse_t3_model_route(
    raw_model: str,
    *,
    local_host_alias: str = "local",
    known_hosts: Iterable[str] = (),
    instance_map: Mapping[str, str] | None = None,
    known_providers: Iterable[str] | None = None,
) -> T3ModelRoute:
    """Parse and validate a T3 model route string.

    Grammar:
    - Optional leading ``t3/`` prefix.
    - 4-part ``t3/<host>/<provider>/<model>`` when the first segment is in
      ``known_hosts`` (or equals ``local_host_alias``), or when ``known_hosts``
      is empty and there are 3+ segments after ``t3/`` with a valid host alias
      and a known provider in the second segment.
    - 3-part shorthand ``t3/<provider>/<model>`` when the first segment is a
      known provider (built-in or key in ``instance_map``), defaulting
      ``host=local_host_alias`` and preserving ``/`` within ``<model>``.
    """
    if not isinstance(raw_model, str) or not raw_model:
        raise T3RouteError("T3 model route must be a non-empty string")
    if raw_model != raw_model.strip() or _CONTROL_OR_WS_RE.search(raw_model):
        raise T3RouteError(f"T3 model route {raw_model!r} must not contain whitespace or control characters")

    _validate_host_alias(local_host_alias, label="local_host_alias")

    normalized_known_hosts: set[str] = set()
    for h in known_hosts:
        normalized_known_hosts.add(_validate_host_alias(h, label="known_hosts entry"))
    has_explicit_known_hosts = bool(normalized_known_hosts)
    allowed_hosts = normalized_known_hosts | {local_host_alias}

    effective_instance_map: dict[str, str] = {}
    if instance_map:
        for prov, inst in instance_map.items():
            if not isinstance(prov, str) or not PROVIDER_NAME_RE.fullmatch(prov):
                raise T3RouteError(f"Invalid provider name in instance_map: {prov!r}")
            if not isinstance(inst, str) or not inst.strip() or _CONTROL_OR_WS_RE.search(inst):
                raise T3RouteError(f"Invalid instance_id for provider {prov!r}: {inst!r}")
            effective_instance_map[prov] = inst

    base_providers = DEFAULT_KNOWN_PROVIDERS if known_providers is None else frozenset(known_providers)
    all_known_providers = set(base_providers) | set(effective_instance_map.keys())

    body = raw_model.removeprefix("t3/")
    if not body or body == "t3":
        raise T3RouteError(f"Malformed T3 model route {raw_model!r}: missing provider and model")

    segments = body.split("/")
    if any(seg == "" for seg in segments):
        raise T3RouteError(f"Malformed T3 model route {raw_model!r}: empty path segment")
    if len(segments) < 2:
        raise T3RouteError(
            f"Malformed T3 model route {raw_model!r}: expected t3/<provider>/<model> or t3/<host>/<provider>/<model>"
        )

    first = segments[0]
    host: str
    provider: str
    model: str

    if first in allowed_hosts:
        if len(segments) < 3:
            raise T3RouteError(
                f"Malformed T3 model route {raw_model!r}: explicit host {first!r} requires <provider>/<model>"
            )
        host = first
        provider = segments[1]
        model = "/".join(segments[2:])
        if provider not in all_known_providers:
            raise T3RouteError(
                f"Unknown T3 provider {provider!r} in route {raw_model!r}; "
                f"known providers: {', '.join(sorted(all_known_providers))}"
            )
    elif first in all_known_providers:
        host = local_host_alias
        provider = first
        model = "/".join(segments[1:])
    else:
        # Neither an allowed host nor a known provider.
        if len(segments) >= 3 and not has_explicit_known_hosts:
            if not HOST_ALIAS_RE.fullmatch(first):
                raise T3RouteError(
                    f"Invalid T3 host alias {first!r} in route {raw_model!r}: "
                    f"must match {HOST_ALIAS_RE.pattern}"
                )
            if segments[1] not in all_known_providers:
                raise T3RouteError(
                    f"Unknown T3 provider {segments[1]!r} in route {raw_model!r}; "
                    f"known providers: {', '.join(sorted(all_known_providers))}"
                )
            host = first
            provider = segments[1]
            model = "/".join(segments[2:])
        elif len(segments) >= 3 and segments[1] in all_known_providers:
            raise T3RouteError(
                f"Unknown T3 host {first!r} in route {raw_model!r}; "
                f"configured hosts: {', '.join(sorted(allowed_hosts))}"
            )
        else:
            raise T3RouteError(
                f"Unknown T3 host or provider {first!r} in route {raw_model!r}; "
                f"known providers: {', '.join(sorted(all_known_providers))}"
            )

    _validate_host_alias(host)
    _validate_model_id(model, raw_model)

    instance_id = effective_instance_map.get(provider, f"{provider}-hermes")
    return T3ModelRoute(
        host=host,
        provider=provider,
        instance_id=instance_id,
        model=model,
        raw=raw_model,
    )
