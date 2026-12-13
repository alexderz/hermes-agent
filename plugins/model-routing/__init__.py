"""model-routing: subscription fuel gauge and the static role-to-model policy.

Registers ``/routing`` (in-session usage), ``hermes model-routing collect|status|policy|pool``
(the collector runs on a systemd user timer), and the read-only ``model_policy`` tool. The meter
reports quota and policy; it never picks or switches a model.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

TOOL_SCHEMA: dict[str, Any] = {
    "name": "model_policy",
    "description": (
        "Read the live role-to-model policy (model-policy.yaml) and resolve role defaults. "
        "Read-only: it never changes the policy or a session's model."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["get", "resolve"],
                "description": "get the whole policy, or resolve one role.",
                "default": "get",
            },
            "role": {
                "type": "string",
                "description": "Role name to resolve (action=resolve).",
            },
        },
        "required": [],
    },
}


def _status_command(raw_args: str = "") -> str:
    from . import core
    return core.render_text(core.load_state())


def _policy_state() -> dict[str, Any]:
    from . import policy
    document = policy.load_policy()
    summary = policy.summarize_policy(document)
    roles = summary["roles"] if summary else {}
    return {
        "present": document is not None,
        "path": str(policy.policy_path()),
        "policy": summary,
        "summary": summary,
        "resolved_roles": {name: policy.resolve_role(name, document) for name in roles},
    }


def handle_model_policy(args: Mapping[str, Any] | None = None, session_id: Any = None,
                        **_kwargs: Any) -> str:
    from . import policy
    payload = args if isinstance(args, Mapping) else {}
    action = str(payload.get("action") or "get").strip().casefold()
    document = policy.load_policy()
    summary = policy.summarize_policy(document)
    if action == "resolve":
        role = str(payload.get("role") or "").strip()
        if not role:
            return json.dumps({"ok": False, "error": "role is required for action=resolve"})
        return json.dumps({
            "ok": True,
            "present": document is not None,
            "path": str(policy.policy_path()),
            "role": role,
            "resolved": policy.resolve_role(role, document),
            "policy": summary,
        }, sort_keys=True)
    if action != "get":
        return json.dumps({"ok": False, "error": f"unknown action {action!r}"})
    roles = summary["roles"] if summary else {}
    return json.dumps({
        "ok": True,
        "present": document is not None,
        "path": str(policy.policy_path()),
        "policy": summary,
        "resolved_roles": {name: policy.resolve_role(name, document) for name in roles},
    }, sort_keys=True)


def _setup_cli(parser) -> None:
    from . import policy
    sub = parser.add_subparsers(dest="routing_cmd")
    sub.add_parser("collect", help="Read every subscription's usage once and update the routing state")
    st = sub.add_parser("status", help="Show each pool's quota, pace and fuel-gauge label")
    st.add_argument("--json", action="store_true", help="Print the raw state document")
    pol = sub.add_parser("policy", help="Show the live role-to-model policy")
    pol.add_argument("--json", action="store_true", help="Print the policy as JSON")
    pool = sub.add_parser("pool", help="Set one pool's operational status")
    pool.add_argument("pool_id", help="Pool id, e.g. agy-gemini")
    pool.add_argument("status", choices=list(policy.POOL_STATUSES))
    pool.add_argument("--provider", help="Substitute provider (status=substitute)")
    pool.add_argument("--model", help="Substitute model (status=substitute)")


def _run_cli(args) -> int:
    from . import core, policy
    cmd = getattr(args, "routing_cmd", None) or "status"
    if cmd == "collect":
        state = core.collect()
        print(core.render_text(state))
        return 0
    if cmd == "policy":
        state = _policy_state()
        if getattr(args, "json", False):
            print(json.dumps(state, indent=1, sort_keys=True))
        elif state["present"]:
            print(policy.render_policy_text(policy.load_policy()))
        else:
            print(f"No model policy file at {state['path']}.")
        return 0
    if cmd == "pool":
        try:
            result = policy.set_pool_status(args.pool_id, args.status,
                                            provider=getattr(args, "provider", None),
                                            model=getattr(args, "model", None))
        except policy.PolicyError as exc:
            print(f"model-routing: {exc}")
            return 1
        print(f"Updated {result['pool']} -> {result['status']} in {result['path']}.")
        summary = result.get("policy") or {}
        pools = summary.get("pools") or {}
        if pools:
            print("Pools: " + "; ".join(f"{pid} {entry['status']}" for pid, entry in pools.items()))
        return 0
    state = core.load_state()
    print(json.dumps(state, indent=1) if getattr(args, "json", False) else core.render_text(state))
    return 0


def register(ctx) -> None:
    ctx.register_command("routing", _status_command,
                         description="Subscription fuel gauge and the live role policy")
    ctx.register_cli_command("model-routing", "Subscription fuel gauge and the role-to-model policy",
                             _setup_cli, _run_cli)
    ctx.register_tool(
        name="model_policy",
        toolset="model-routing",
        schema=TOOL_SCHEMA,
        handler=handle_model_policy,
        emoji="⛽",
        deferrable=False,
        description=TOOL_SCHEMA["description"],
    )
