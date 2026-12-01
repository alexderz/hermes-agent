import assert from "node:assert/strict";
import hermesToolsExtension, * as ext from "../assets/hermes-mcp-ext.ts";

const failures: string[] = [];

function check(name: string, fn: () => void | Promise<void>): Promise<void> {
  return Promise.resolve()
    .then(() => fn())
    .then(() => {
      console.log(`PASS ${name}`);
    })
    .catch((err: unknown) => {
      const message = err instanceof Error ? err.stack || err.message : String(err);
      console.log(`FAIL ${name}\n${message}`);
      failures.push(name);
    });
}

function legacyJsonSchemaToTypeBox(Type: any, schema: any): any {
  const fallback = () =>
    Type?.Unknown ? Type.Unknown() : Type?.Any ? Type.Any() : { type: "object", additionalProperties: true };
  if (!schema || typeof schema !== "object") return fallback();
  if (schema.type === "object" || schema.properties) {
    if (typeof Type?.Object === "function") {
      const props: Record<string, any> = {};
      const req = new Set<string>(Array.isArray(schema.required) ? schema.required : []);
      for (const [k, v] of Object.entries<any>(schema.properties || {})) {
        const inner = legacyJsonSchemaToTypeBox(Type, v);
        props[k] = req.has(k) || typeof Type?.Optional !== "function" ? inner : Type.Optional(inner);
      }
      return Type.Object(props);
    }
    return fallback();
  }
  if (schema.type === "string" && typeof Type?.String === "function") {
    return Type.String({ description: schema.description });
  }
  if (schema.type === "integer" && typeof Type?.Integer === "function") {
    return Type.Integer({ description: schema.description });
  }
  if (schema.type === "number" && typeof Type?.Number === "function") {
    return Type.Number({ description: schema.description });
  }
  if (schema.type === "boolean" && typeof Type?.Boolean === "function") {
    return Type.Boolean({ description: schema.description });
  }
  if (schema.type === "array" && typeof Type?.Array === "function") {
    return Type.Array(legacyJsonSchemaToTypeBox(Type, schema.items));
  }
  return fallback();
}

const Type = {
  Union: (items: any[]) => ({ kind: "Union", items }),
  Literal: (value: unknown) => ({ kind: "Literal", value }),
  String: (opts?: Record<string, unknown>) => ({ kind: "String", ...(opts || {}) }),
  Integer: (opts?: Record<string, unknown>) => ({ kind: "Integer", ...(opts || {}) }),
  Number: (opts?: Record<string, unknown>) => ({ kind: "Number", ...(opts || {}) }),
  Boolean: (opts?: Record<string, unknown>) => ({ kind: "Boolean", ...(opts || {}) }),
  Optional: (inner: unknown) => ({ kind: "Optional", inner }),
  Object: (props: Record<string, unknown>) => ({ kind: "Object", props }),
  Array: (items: unknown) => ({ kind: "Array", items }),
  Unknown: () => ({ kind: "Unknown" }),
};

const secretKind = {
  type: "string",
  description: "Where the secret lives",
  enum: ["", "secret_env", "secret_file"],
};

const LEADING = "L".repeat(43);
const SECOND = "S".repeat(43);
const BEARER = "bearer-CANARY-value";

function marker(token: string): string {
  return `<!-- hermes-turn-lease:v1:${token} -->`;
}

function wrap(tag: string, token: string, body: string, instructions = "rules"): string {
  return (
    `<${tag}>\n${instructions}\n</${tag}>\n\n<user_request>\n` +
    `${marker(token)}\n${body}\n</user_request>`
  );
}

function wrapClean(tag: string, body: string, instructions = "rules"): string {
  return `<${tag}>\n${instructions}\n</${tag}>\n\n<user_request>\n${body}\n</user_request>`;
}

function jsonResponse(payload: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: {
      get(name: string) {
        const key = name.toLowerCase();
        if (key === "content-type") return "application/json";
        if (key === "mcp-session-id") return "sess-ext";
        return null;
      },
    },
    text: async () => JSON.stringify(payload),
  };
}

async function main(): Promise<void> {
  await check("secret_kind is a union of literals and legacy drops enum", () => {
    const convert = ext.jsonSchemaToTypeBox;
    assert.equal(typeof convert, "function");
    const product = convert(Type, secretKind);
    assert.equal(product.kind, "Union");
    assert.deepEqual(
      product.items.map((item: { value: string }) => item.value),
      ["", "secret_env", "secret_file"],
    );
    const legacy = legacyJsonSchemaToTypeBox(Type, secretKind);
    assert.equal(legacy.kind, "String");
    assert.equal(legacy.enum, undefined);
  });

  await check("missing Union or Literal keeps enum on String", () => {
    const convert = ext.jsonSchemaToTypeBox;
    const noUnion = { ...Type, Union: undefined };
    const noLiteral = { ...Type, Literal: undefined };
    for (const typed of [noUnion, noLiteral]) {
      const got = convert(typed, secretKind);
      assert.equal(got.kind, "String");
      assert.deepEqual(got.enum, ["", "secret_env", "secret_file"]);
    }
  });

  await check("optional timeout stays an optional integer", () => {
    const convert = ext.jsonSchemaToTypeBox;
    const got = convert(Type, {
      type: "object",
      properties: { timeout: { type: "integer", description: "seconds" } },
      required: [],
    });
    assert.equal(got.kind, "Object");
    assert.equal(got.props.timeout.kind, "Optional");
    assert.equal(got.props.timeout.inner.kind, "Integer");
  });

  await check("applyTurnLeaseMarker stores only the leading line", () => {
    const apply = ext.applyTurnLeaseMarker;
    assert.equal(typeof apply, "function");
    const applied = apply(`${marker(LEADING)}\nplease ${marker(SECOND)} go`);
    assert.equal(applied.token, LEADING);
    assert.equal(applied.text, "please  go");
    assert.equal(applied.text.includes("hermes-turn-lease"), false);
    const short = apply(`<!-- hermes-turn-lease:v1:short -->\n${marker(SECOND)}tail`);
    assert.equal(short.token, null);
    assert.equal(short.text, "tail");
    const mid = apply(`plain\n${marker(SECOND)}`);
    assert.equal(mid.token, null);
    assert.equal(mid.text.includes(SECOND), false);
  });

  await check("applyTurnLeaseMarker unwraps anchored t3 envelopes only", () => {
    const apply = ext.applyTurnLeaseMarker;
    const instructions = apply(wrap("t3_code_instructions", LEADING, "body"));
    assert.equal(instructions.token, LEADING);
    assert.equal(instructions.text, wrapClean("t3_code_instructions", "body"));
    assert.equal(instructions.text.includes("hermes-turn-lease"), false);
    assert.equal(instructions.text.includes("<t3_code_instructions>"), true);
    assert.equal(instructions.text.includes("<user_request>"), true);

    const crlf = apply(
      "<t3_code_instructions>\r\nrules\r\n</t3_code_instructions>\r\n\r\n<user_request>\r\n" +
        `${marker(LEADING)}\r\nbody\r\n</user_request>`,
    );
    assert.equal(crlf.token, LEADING);
    assert.equal(
      crlf.text,
      "<t3_code_instructions>\r\nrules\r\n</t3_code_instructions>\r\n\r\n<user_request>\r\nbody\r\n</user_request>",
    );

    const orchestration = apply(wrap("t3_code_orchestration_instructions", SECOND, "orch"));
    assert.equal(orchestration.token, SECOND);
    assert.equal(orchestration.text, wrapClean("t3_code_orchestration_instructions", "orch"));
    assert.equal(orchestration.text.includes("hermes-turn-lease"), false);

    const pasted = "plain user text\n" + wrap("t3_code_instructions", LEADING, "body");
    const pastedApplied = apply(pasted);
    assert.equal(pastedApplied.token, null);
    assert.equal(
      pastedApplied.text,
      "plain user text\n<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n<user_request>\n\nbody\n</user_request>",
    );

    const line2 =
      "<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n<user_request>\n" +
      `not first\n${marker(LEADING)}\n</user_request>`;
    const line2Applied = apply(line2);
    assert.equal(line2Applied.token, null);
    assert.equal(
      line2Applied.text,
      "<t3_code_instructions>\nrules\n</t3_code_instructions>\n\n<user_request>\nnot first\n\n</user_request>",
    );

    const second =
      "<t3_code_instructions>\n" +
      `ignore ${marker(SECOND)}\n` +
      "</t3_code_instructions>\n\n<user_request>\n" +
      `${marker(LEADING)}\n` +
      `body ${marker(SECOND)}\n` +
      "<user_request>\n" +
      `${marker(LEADING)}\n` +
      "</user_request>\n</user_request>";
    const secondApplied = apply(second);
    assert.equal(secondApplied.token, LEADING);
    assert.equal(secondApplied.text.includes(LEADING), false);
    assert.equal(secondApplied.text.includes(SECOND), false);
    assert.equal(secondApplied.text.includes("<t3_code_instructions>"), true);
    assert.equal(secondApplied.text.includes("<user_request>"), true);
    assert.equal(
      secondApplied.text,
      "<t3_code_instructions>\nignore \n</t3_code_instructions>\n\n<user_request>\n" +
        "body \n<user_request>\n\n</user_request>\n</user_request>",
    );

    const short = apply(
      "<t3_code_orchestration_instructions>\nrules\n</t3_code_orchestration_instructions>\n\n<user_request>\n" +
        `<!-- hermes-turn-lease:v1:short -->\nkeep ${marker(SECOND)}\n</user_request>`,
    );
    assert.equal(short.token, null);
    assert.equal(short.text.includes("short"), false);
    assert.equal(short.text.includes(SECOND), false);
    assert.equal(
      short.text,
      "<t3_code_orchestration_instructions>\nrules\n</t3_code_orchestration_instructions>\n\n<user_request>\nkeep \n</user_request>",
    );
  });

  const calls: Array<{ method: string; headers: Record<string, string> }> = [];
  const logs: string[] = [];
  const originalError = console.error;
  console.error = (...args: unknown[]) => {
    logs.push(args.map((item) => String(item)).join(" "));
  };
  let failMode: "ok" | "http" | "throw" | "tool-error" | "is-error" = "ok";

  globalThis.fetch = (async (_url: string, init: { headers?: Record<string, string>; body?: string }) => {
    const body = JSON.parse(String(init.body || "{}"));
    const headers = init.headers || {};
    calls.push({ method: String(body.method), headers: { ...headers } });
    if (failMode === "throw" && body.method === "tools/call") {
      throw new Error(`network ${BEARER} ${LEADING}`);
    }
    if (failMode === "http" && body.method === "tools/call") {
      return jsonResponse({ error: { message: `bad ${BEARER} ${LEADING}` } }, 500);
    }
    if (body.method === "initialize") {
      return jsonResponse({
        jsonrpc: "2.0",
        id: body.id,
        result: { protocolVersion: "2025-03-26", capabilities: {} },
      });
    }
    if (body.method === "tools/list") {
      return jsonResponse({
        jsonrpc: "2.0",
        id: body.id,
        result: {
          tools: [
            {
              name: "todo_list",
              description: "Todos",
              inputSchema: { type: "object", properties: {}, required: [] },
            },
          ],
        },
      });
    }
    if (failMode === "tool-error") {
      return jsonResponse({
        jsonrpc: "2.0",
        id: body.id,
        error: { code: -32000, message: `tool ${BEARER} ${LEADING}` },
      });
    }
    if (failMode === "is-error") {
      return jsonResponse({
        jsonrpc: "2.0",
        id: body.id,
        result: { isError: true, content: [{ type: "text", text: `err ${BEARER} ${LEADING}` }] },
      });
    }
    return jsonResponse({
      jsonrpc: "2.0",
      id: body.id,
      result: { content: [{ type: "text", text: "ok" }], isError: false },
    });
  }) as typeof fetch;

  process.env.HERMES_TOOLS_URL = "http://127.0.0.1:9/mcp";
  process.env.HERMES_TOOLS_TOKEN = BEARER;

  const handlers: Record<string, (event?: any) => void> = {};
  const tools: any[] = [];
  const pi = {
    on(event: string, fn: (event?: any) => void) {
      handlers[event] = fn;
    },
    registerTool(def: any) {
      tools.push(def);
    },
    typebox: { Type },
  };

  await check("extension registers input hook and tools", async () => {
    await hermesToolsExtension(pi);
    assert.equal(typeof handlers.input, "function");
    assert.equal(typeof handlers.before_agent_start, "function");
    assert.equal(typeof handlers.before_prompt, "function");
    assert.equal(typeof handlers.agent_end, "function");
    assert.equal(typeof handlers.turn_end, "function");
    assert.equal(typeof handlers.cancel, "function");
    assert.equal(typeof handlers.disconnect, "function");
    assert.equal(tools.length, 1);
    assert.equal(calls.some((call) => call.method === "tools/call"), false);
    assert.equal(logs.join("\n").includes(BEARER), false);
  });

  function leaseHeader(): string | undefined {
    const last = [...calls].reverse().find((call) => call.method === "tools/call");
    return last?.headers["X-Hermes-Turn-Lease"];
  }

  async function callTool(): Promise<string> {
    const before = calls.length;
    const result = await tools[0].execute("call-1", {});
    const sent = calls.slice(before).find((call) => call.method === "tools/call");
    assert.equal(sent?.headers.Authorization, `Bearer ${BEARER}`);
    const text = JSON.stringify(result);
    return text;
  }

  await check("input hook stores the leading token and tools/call sends it", async () => {
    const event = { text: `${marker(LEADING)}\nplease ${marker(SECOND)} go` };
    handlers.input(event);
    assert.equal(event.text, "please  go");
    assert.equal(event.text.includes(LEADING), false);
    assert.equal(event.text.includes(SECOND), false);
    assert.equal(logs.join("\n").includes(LEADING), false);
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), LEADING);
    await callTool();
    assert.equal(leaseHeader(), LEADING);
  });

  await check("no marker keeps calls bearer-only", async () => {
    const event = { prompt: "plain prompt" };
    handlers.before_prompt(event);
    assert.equal(event.prompt, "plain prompt");
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), undefined);
  });

  await check("wrapped t3 instructions store the inner lease for tools/call", async () => {
    const event = { text: wrap("t3_code_instructions", LEADING, `body ${marker(SECOND)}`) };
    handlers.input(event);
    assert.equal(event.text, wrapClean("t3_code_instructions", "body "));
    assert.equal(event.text.includes("hermes-turn-lease"), false);
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), LEADING);
  });

  await check("wrapped orchestration prompt stores its lease", async () => {
    const event = { prompt: wrap("t3_code_orchestration_instructions", SECOND, "orch") };
    handlers.before_prompt(event);
    assert.equal(event.prompt, wrapClean("t3_code_orchestration_instructions", "orch"));
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), SECOND);
  });

  await check("completion cancel disconnect and exit clear the lease", async () => {
    for (const name of ["agent_end", "turn_end", "cancel", "disconnect"] as const) {
      handlers.input({ text: `${marker(LEADING)}\nagain` });
      calls.length = 0;
      await callTool();
      assert.equal(leaseHeader(), LEADING);
      handlers[name]({});
      calls.length = 0;
      await callTool();
      assert.equal(leaseHeader(), undefined);
    }
    handlers.input({ input: `${marker(LEADING)}\nexit-path` });
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), LEADING);
    process.emit("exit", 0);
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), undefined);
  });

  await check("errors do not contain the token or the bearer", async () => {
    handlers.input({ text: `${marker(LEADING)}\nerr` });
    failMode = "http";
    calls.length = 0;
    let text = await callTool();
    assert.equal(text.includes(BEARER), false);
    assert.equal(text.includes(LEADING), false);
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), undefined);

    handlers.input({ text: `${marker(LEADING)}\nerr` });
    failMode = "throw";
    text = await callTool();
    assert.equal(text.includes(BEARER), false);
    assert.equal(text.includes(LEADING), false);
    failMode = "ok";
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), undefined);

    handlers.input({ text: `${marker(LEADING)}\nerr` });
    failMode = "tool-error";
    text = await callTool();
    assert.equal(text.includes(BEARER), false);
    assert.equal(text.includes(LEADING), false);
    failMode = "ok";
    calls.length = 0;
    await callTool();
    assert.equal(leaseHeader(), undefined);

    handlers.input({ text: `${marker(LEADING)}\nerr` });
    failMode = "is-error";
    text = await callTool();
    assert.equal(text.includes(BEARER), false);
    assert.equal(text.includes(LEADING), false);
    assert.equal(logs.join("\n").includes(BEARER), false);
    assert.equal(logs.join("\n").includes(LEADING), false);
    console.error = originalError;
  });

  if (failures.length) {
    console.error(`\n${failures.length} failed`);
    process.exit(1);
  }
  console.log("all checks passed");
}

main().catch((err: unknown) => {
  console.error(err);
  process.exit(1);
});
