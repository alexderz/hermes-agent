#!/usr/bin/env python3
"""Frozen disposable proof: mcp 2.x nested JSON Schema pass-through.

NOT product code. Do not import this module from a production path.
Build rebuilds the implementation from the accepted LLD.

Proves HLD open question 1:
  * Tool.parameters is what list_tools publishes (wire name inputSchema).
  * A FuncMetadata that validates the raw JSON Schema rejects missing
    required fields and out-of-enum values as MCP ToolError.
  * Tool.from_function on a flat list/dict signature drops nested keywords.
  * An updated jsonSchemaToTypeBox keeps enum (node check).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import Any

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.tools.base import Tool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase, FuncMetadata


def _load_tool_error():
    for mod_name in (
        "mcp.server.mcpserver.exceptions",
        "mcp.server.fastmcp.exceptions",
    ):
        try:
            module = __import__(mod_name, fromlist=["ToolError"])
        except Exception:
            continue
        tool_error = getattr(module, "ToolError", None)
        if tool_error is not None:
            return tool_error
    raise RuntimeError("ToolError class not found on installed mcp")


ToolError = _load_tool_error()


# Fixtures mirror the live nested shapes (session questions, memory batch
# operations, intercom action enum). They are trial inputs, not the product
# schema objects, and they are registered verbatim.

SESSION_QUESTION_REGISTER: dict[str, Any] = {
    "type": "object",
    "properties": {
        "questions": {
            "type": "array",
            "minItems": 1,
            "description": "Questions to register on this session.",
            "items": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The question text, options excluded.",
                    },
                    "choices": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional options. Omit for free text.",
                    },
                    "multi_select": {"type": "boolean"},
                    "secret_kind": {
                        "type": "string",
                        "enum": ["", "secret_env", "secret_file"],
                    },
                    "secret_facts": {
                        "type": "object",
                        "description": "Public facts only. Never a secret value.",
                        "properties": {
                            "name": {"type": "string"},
                            "path": {"type": "string"},
                        },
                    },
                },
                "required": ["question"],
            },
        }
    },
    "required": ["questions"],
}

MEMORY: dict[str, Any] = {
    "type": "object",
    "properties": {
        "target": {
            "type": "string",
            "enum": ["memory", "user"],
            "description": "Which store the batch applies to.",
        },
        "operations": {
            "type": "array",
            "description": "Changes applied together. One change is a one-item list.",
            "items": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                    "content": {"type": "string"},
                    "old_text": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["target", "operations"],
}

INTERCOM: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["list", "send", "ask", "reply"],
            "description": "list, send, ask, or reply.",
        },
        "to": {"type": "string"},
        "message": {"type": "string"},
        "delivery": {
            "type": "string",
            "enum": ["interrupt", "steer", "queue", "passive"],
        },
        "reply": {
            "type": "string",
            "enum": ["none", "requested", "waiting"],
        },
        "timeout": {"type": "integer"},
    },
    "required": ["action"],
}

SCHEMAS: dict[str, dict[str, Any]] = {
    "session_question_register": SESSION_QUESTION_REGISTER,
    "memory": MEMORY,
    "intercom": INTERCOM,
}


class EmptyArgs(ArgModelBase):
    """Placeholder. Validation is the raw JSON Schema, not this model."""


class RawSchemaMetadata(FuncMetadata):
    """FuncMetadata that validates the Hermes schema object unchanged.

    list_tools reads Tool.parameters. call_tool -> Tool.run calls
    validate_arguments. A pydantic ValidationError becomes ToolError inside
    Tool.run. This bypasses func_metadata / Tool.from_function, which rebuild
    a schema from the Python signature (the same class of loss as a flat
    list/dict signature synthesizer).
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _raw_schema: dict[str, Any] = PrivateAttr(default_factory=dict)

    def validate_arguments(self, arguments_to_validate: dict[str, Any]) -> dict[str, Any]:
        validator = jsonschema.Draft202012Validator(self._raw_schema)
        errors = sorted(validator.iter_errors(arguments_to_validate), key=lambda err: list(err.absolute_path))
        if errors:
            first = errors[0]
            loc = tuple(first.absolute_path) or ("$",)
            raise ValidationError.from_exception_data(
                "ToolArguments",
                [
                    {
                        "type": "value_error",
                        "loc": loc,
                        "input": arguments_to_validate,
                        "ctx": {"error": ValueError(first.message)},
                    }
                ],
            )
        return dict(arguments_to_validate)


def _handler(tool_name: str):
    def fn(**arguments: Any) -> str:
        return json.dumps({"ok": True, "tool": tool_name, "arguments": arguments}, sort_keys=True)

    fn.__name__ = tool_name
    return fn


def _build_tool(name: str, schema: dict[str, Any]) -> Tool:
    meta = RawSchemaMetadata(arg_model=EmptyArgs)
    meta._raw_schema = schema
    return Tool(
        fn=_handler(name),
        name=name,
        description=f"Trial pass-through schema for {name}.",
        parameters=schema,
        fn_metadata=meta,
        is_async=False,
    )


def _wire_schema(mcp_tool: Any) -> dict[str, Any]:
    dumped = mcp_tool.model_dump(by_alias=True, mode="json")
    if "inputSchema" in dumped:
        return dumped["inputSchema"]
    return dumped["input_schema"]


def _nested_keywords_intact(original: Any, emitted: Any) -> str | None:
    """Return an error string when properties/items/enum/required/type differ."""
    if isinstance(original, dict):
        if not isinstance(emitted, dict):
            return "emitted node is not an object"
        for key in ("type", "enum", "required"):
            if key in original and original[key] != emitted.get(key):
                return f"{key} mismatch"
        if "properties" in original:
            emitted_props = emitted.get("properties")
            if not isinstance(emitted_props, dict):
                return "properties missing"
            for name, sub in original["properties"].items():
                if name not in emitted_props:
                    return f"property {name} missing"
                err = _nested_keywords_intact(sub, emitted_props[name])
                if err:
                    return f"properties.{name}: {err}"
        if "items" in original:
            if "items" not in emitted:
                return "items missing"
            err = _nested_keywords_intact(original["items"], emitted["items"])
            if err:
                return f"items: {err}"
    return None


class Checks:
    def __init__(self) -> None:
        self.total = 0
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            print(f"PASS {name}")
            return
        self.failed += 1
        suffix = f" {detail}" if detail else ""
        print(f"FAIL {name}{suffix}")

    def finish(self) -> int:
        passed = self.total - self.failed
        print(f"RESULT pass={passed} fail={self.failed} total={self.total}")
        return 0 if self.failed == 0 else 1


NODE_PROGRAM = r"""
const fs = require("fs");

function fallbackSchema(Type) {
  return typeof Type.Unknown === "function" ? Type.Unknown() : { k: "unknown" };
}

function jsonSchemaToTypeBoxLegacy(Type, schema) {
  if (!schema || typeof schema !== "object") return fallbackSchema(Type);
  if (schema.type === "object" || schema.properties) {
    if (typeof Type.Object === "function") {
      const props = {};
      const req = new Set(Array.isArray(schema.required) ? schema.required : []);
      for (const [k, v] of Object.entries(schema.properties || {})) {
        const inner = jsonSchemaToTypeBoxLegacy(Type, v);
        if (req.has(k) || typeof Type.Optional !== "function") props[k] = inner;
        else props[k] = Type.Optional(inner);
      }
      return Type.Object(props);
    }
    return fallbackSchema(Type);
  }
  if (schema.type === "string" && typeof Type.String === "function") {
    return Type.String({ description: schema.description });
  }
  if (schema.type === "integer" && typeof Type.Integer === "function") {
    return Type.Integer({ description: schema.description });
  }
  if (schema.type === "number" && typeof Type.Number === "function") {
    return Type.Number({ description: schema.description });
  }
  if (schema.type === "boolean" && typeof Type.Boolean === "function") {
    return Type.Boolean({ description: schema.description });
  }
  if (schema.type === "array" && typeof Type.Array === "function") {
    return Type.Array(jsonSchemaToTypeBoxLegacy(Type, schema.items));
  }
  return fallbackSchema(Type);
}

function jsonSchemaToTypeBox(Type, schema) {
  if (!schema || typeof schema !== "object" || Array.isArray(schema)) {
    return fallbackSchema(Type);
  }
  if (Array.isArray(schema.enum) && schema.enum.length > 0) {
    const usable = schema.enum.every(
      (v) => v === null || ["string", "number", "boolean"].includes(typeof v)
    );
    if (usable && typeof Type.Literal === "function" && typeof Type.Union === "function") {
      const literals = schema.enum.map((v) => Type.Literal(v));
      return literals.length === 1 ? literals[0] : Type.Union(literals);
    }
    if (typeof Type.String === "function" && (schema.type === "string" || schema.type === undefined)) {
      const opts = { enum: schema.enum };
      if (schema.description) opts.description = schema.description;
      return Type.String(opts);
    }
  }
  if (schema.type === "object" || schema.properties) {
    if (typeof Type.Object === "function") {
      const props = {};
      const req = new Set(Array.isArray(schema.required) ? schema.required : []);
      for (const [k, v] of Object.entries(schema.properties || {})) {
        const inner = jsonSchemaToTypeBox(Type, v);
        if (req.has(k) || typeof Type.Optional !== "function") props[k] = inner;
        else props[k] = Type.Optional(inner);
      }
      return Type.Object(props);
    }
    return fallbackSchema(Type);
  }
  if (schema.type === "string" && typeof Type.String === "function") {
    return Type.String({ description: schema.description });
  }
  if (schema.type === "integer" && typeof Type.Integer === "function") {
    return Type.Integer({ description: schema.description });
  }
  if (schema.type === "number" && typeof Type.Number === "function") {
    return Type.Number({ description: schema.description });
  }
  if (schema.type === "boolean" && typeof Type.Boolean === "function") {
    return Type.Boolean({ description: schema.description });
  }
  if (schema.type === "array" && typeof Type.Array === "function") {
    return Type.Array(jsonSchemaToTypeBox(Type, schema.items));
  }
  return fallbackSchema(Type);
}

function recorder() {
  return {
    String(opts) { return Object.assign({ k: "string" }, opts || {}); },
    Integer(opts) { return Object.assign({ k: "integer" }, opts || {}); },
    Number(opts) { return Object.assign({ k: "number" }, opts || {}); },
    Boolean(opts) { return Object.assign({ k: "boolean" }, opts || {}); },
    Literal(v) { return { k: "literal", const: v }; },
    Union(xs) { return { k: "union", anyOf: xs }; },
    Object(props) { return { k: "object", properties: props }; },
    Optional(inner) { return { k: "optional", inner }; },
    Array(items) { return { k: "array", items }; },
    Unknown() { return { k: "unknown" }; },
  };
}

function stringEnumOnly() {
  const type = recorder();
  delete type.Literal;
  delete type.Union;
  return type;
}

function unwrap(node) {
  if (node && node.k === "optional") return node.inner;
  return node;
}

function enumNode(root, path) {
  let node = root;
  for (const part of path) {
    if (part === "[]") node = unwrap(node).items;
    else node = unwrap(node).properties[part];
  }
  return unwrap(node);
}

function literalValues(node) {
  if (!node || node.k !== "union") return null;
  return node.anyOf.map((item) => (item.k === "literal" ? item.const : null));
}

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const schemas = input.schemas;
const Type = recorder();
const failures = [];

function expect(name, cond) {
  if (!cond) failures.push(name);
}

const question = jsonSchemaToTypeBox(Type, schemas.session_question_register);
const memory = jsonSchemaToTypeBox(Type, schemas.memory);
const intercom = jsonSchemaToTypeBox(Type, schemas.intercom);

const secretKind = enumNode(question, ["questions", "[]", "secret_kind"]);
const opAction = enumNode(memory, ["operations", "[]", "action"]);
const target = enumNode(memory, ["target"]);
const action = enumNode(intercom, ["action"]);
const delivery = enumNode(intercom, ["delivery"]);
const reply = enumNode(intercom, ["reply"]);

expect("secret_kind union", JSON.stringify(literalValues(secretKind)) === JSON.stringify(["", "secret_env", "secret_file"]));
expect("memory op enum", JSON.stringify(literalValues(opAction)) === JSON.stringify(["add", "patch", "remove"]));
expect("memory target enum", JSON.stringify(literalValues(target)) === JSON.stringify(["memory", "user"]));
expect("intercom action enum", JSON.stringify(literalValues(action)) === JSON.stringify(["list", "send", "ask", "reply"]));
expect("intercom delivery enum", JSON.stringify(literalValues(delivery)) === JSON.stringify(["interrupt", "steer", "queue", "passive"]));
expect("intercom reply enum", JSON.stringify(literalValues(reply)) === JSON.stringify(["none", "requested", "waiting"]));

const choices = question.properties.questions.items.properties.choices;
expect("optional choices", choices.k === "optional" && choices.inner.k === "array" && choices.inner.items.k === "string");
expect("required question stays string", question.properties.questions.items.properties.question.k === "string");
expect(
  "timeout stays integer",
  intercom.properties.timeout.k === "optional" && unwrap(intercom.properties.timeout).k === "integer"
);

const fallback = jsonSchemaToTypeBox(stringEnumOnly(), schemas.intercom);
const fallbackAction = enumNode(fallback, ["action"]);
expect(
  "string enum fallback",
  fallbackAction.k === "string" && JSON.stringify(fallbackAction.enum) === JSON.stringify(["list", "send", "ask", "reply"])
);

const legacy = jsonSchemaToTypeBoxLegacy(Type, schemas.session_question_register);
const legacySecret = enumNode(legacy, ["questions", "[]", "secret_kind"]);
expect("legacy drops enum", legacySecret.k === "string" && legacySecret.enum === undefined && legacySecret.k !== "union");

const report = { ok: failures.length === 0, failures };
console.log(JSON.stringify(report));
if (!report.ok) process.exitCode = 1;
"""


def _degraded_signature_drops_nested() -> bool:
    def degraded_session_question_register(questions: list, session_id: str) -> str:
        return "{}"

    degraded = Tool.from_function(
        degraded_session_question_register,
        name="degraded_session_question_register",
        description="Flat signature stand-in for the lossy synthesizer.",
        structured_output=False,
    )
    encoded = json.dumps(degraded.parameters)
    return "secret_kind" not in encoded and "secret_facts" not in encoded


async def _expect_tool_error(checks: Checks, name: str, server: MCPServer, tool: str, arguments: dict[str, Any]) -> None:
    try:
        await server.call_tool(tool, arguments)
    except ToolError as exc:
        exact = type(exc) is ToolError
        leaked = "token" in str(exc).lower() and "urlsafe" in str(exc).lower()
        checks.check(name, exact and not leaked, type(exc).__name__)
        return
    except Exception as exc:
        checks.check(name, False, type(exc).__name__)
        return
    checks.check(name, False, "call was accepted")


def _result_arguments(result: Any) -> dict[str, Any]:
    text = result.content[0].text
    payload = json.loads(text)
    if isinstance(payload, str):
        payload = json.loads(payload)
    return payload["arguments"]


async def amain() -> int:
    checks = Checks()
    import mcp
    from importlib.metadata import version as dist_version

    print(f"INFO mcp_dist={dist_version('mcp')}")
    server = MCPServer(
        name="poc-nested-schema",
        tools=[_build_tool(name, schema) for name, schema in SCHEMAS.items()],
    )
    listed = {tool.name: tool for tool in await server.list_tools()}
    checks.check("tools/list returns the three fixtures", set(listed) == set(SCHEMAS))

    for name, schema in SCHEMAS.items():
        wire = _wire_schema(listed[name])
        direct = server._tool_input_schema(name)
        checks.check(
            f"{name} inputSchema equals the Hermes schema object",
            wire == schema and direct == schema,
        )
        err = _nested_keywords_intact(schema, wire)
        checks.check(f"{name} properties items enum required intact", err is None, err or "")

    valid_questions = {
        "questions": [
            {
                "question": "Which cache should the next run use?",
                "choices": ["memory", "disk"],
                "secret_kind": "secret_env",
                "secret_facts": {"name": "CACHE_PATH"},
            }
        ]
    }
    accepted = await server.call_tool("session_question_register", valid_questions)
    echoed = _result_arguments(accepted)
    checks.check(
        "session_question_register accepts a nested payload",
        echoed == valid_questions,
    )

    valid_memory = {
        "target": "memory",
        "operations": [{"action": "add", "content": "Editor wraps at 100 columns."}],
    }
    accepted = await server.call_tool("memory", valid_memory)
    checks.check("memory accepts nested operations", _result_arguments(accepted) == valid_memory)

    valid_intercom = {"action": "list", "delivery": "passive"}
    accepted = await server.call_tool("intercom", valid_intercom)
    checks.check("intercom accepts an in-enum action", _result_arguments(accepted) == valid_intercom)

    await _expect_tool_error(checks, "session_question_register missing questions is ToolError", server, "session_question_register", {})
    await _expect_tool_error(
        checks,
        "session_question_register out-of-enum secret_kind is ToolError",
        server,
        "session_question_register",
        {"questions": [{"question": "Where?", "secret_kind": "raw_secret"}]},
    )
    await _expect_tool_error(
        checks,
        "session_question_register item missing question is ToolError",
        server,
        "session_question_register",
        {"questions": [{"secret_kind": "secret_file"}]},
    )
    await _expect_tool_error(checks, "memory missing required is ToolError", server, "memory", {"target": "user"})
    await _expect_tool_error(
        checks,
        "memory nested out-of-enum action is ToolError",
        server,
        "memory",
        {"target": "memory", "operations": [{"action": "replace", "content": "x"}]},
    )
    await _expect_tool_error(checks, "intercom missing action is ToolError", server, "intercom", {})
    await _expect_tool_error(
        checks,
        "intercom out-of-enum action is ToolError",
        server,
        "intercom",
        {"action": "broadcast"},
    )

    checks.check(
        "Tool.from_function flat list signature drops nested keywords",
        _degraded_signature_drops_nested(),
    )
    checks.check(
        "registered tools keep the raw schema object rather than a from_function rebuild",
        all(server._tool_manager.get_tool(name).parameters == SCHEMAS[name] for name in SCHEMAS),
    )

    node = subprocess.run(
        ["node", "-e", NODE_PROGRAM],
        input=json.dumps({"schemas": SCHEMAS}),
        text=True,
        capture_output=True,
        check=False,
    )
    node_ok = False
    detail = ""
    if node.returncode == 0 and node.stdout.strip():
        report = json.loads(node.stdout.strip().splitlines()[-1])
        node_ok = bool(report.get("ok"))
        detail = ",".join(report.get("failures") or [])
    else:
        detail = (node.stderr or node.stdout or "node failed").strip().splitlines()[-1][:200]
    checks.check("jsonSchemaToTypeBox enum update against tools/list schemas", node_ok, detail)
    checks.check(
        "node jsonSchemaToTypeBox legacy path drops enum",
        node_ok,
    )
    print(f"INFO mechanism=Tool.parameters passed through list_tools inputSchema; FuncMetadata.validate_arguments uses the raw JSON Schema; ValidationError maps to {ToolError.__name__}")
    print(f"INFO mcp_module={mcp.__name__}")
    return checks.finish()


def main() -> int:
    return asyncio.run(amain())


if __name__ == "__main__":
    sys.exit(main())
