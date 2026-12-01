// Pi / Oh My Pi extension bridging authenticated Streamable HTTP `hermes-tools` MCP.
// Zero external npm imports; reads HERMES_TOOLS_URL and HERMES_TOOLS_TOKEN from process.env.

declare const process: {
  env: Record<string, string | undefined>;
  on: (event: string, listener: (...args: any[]) => void) => void;
  emit: (event: string, ...args: any[]) => boolean;
};

const MCP_PROTOCOL_VERSION = "2025-03-26";
const MAX_TOOL_LIST_PAGES = 10;

let turnLease: string | null = null;

export function applyTurnLeaseMarker(text: string): { text: string; token: string | null } {
  const source = text == null ? "" : typeof text === "string" ? text : String(text);
  const leading = /^<!-- hermes-turn-lease:v1:([A-Za-z0-9_-]{43}) -->$/;
  const any = /<!-- hermes-turn-lease:v1:[A-Za-z0-9_-]{43} -->/g;
  const markerPrefix = "<!-- hermes-turn-lease:v1:";
  // Offset 0 only. A wrapper pasted after user text must not yield a lease.
  const wrapper =
    /^(<(t3_code_instructions|t3_code_orchestration_instructions)>[\s\S]*?<\/\2>\r?\n\r?\n<user_request>\r?\n)/;
  let stored: string | null = null;
  let prefix = "";
  let body = source;
  const wrapped = wrapper.exec(source);
  if (wrapped && wrapped.index === 0) {
    prefix = wrapped[1];
    body = source.slice(prefix.length);
  }
  const nl = body.indexOf("\n");
  const first = nl === -1 ? body : body.slice(0, nl);
  const rest = nl === -1 ? "" : body.slice(nl + 1);
  const line = first.endsWith("\r") ? first.slice(0, -1) : first;
  if (line.startsWith(markerPrefix)) {
    const match = leading.exec(line);
    stored = match ? match[1] : null;
    body = nl === -1 ? "" : rest;
  }
  return { text: (prefix + body).replace(any, ""), token: stored };
}

function scrubSecrets(text: string): string {
  let out = text;
  const bearer = process.env.HERMES_TOOLS_TOKEN || "";
  if (bearer) out = out.split(bearer).join("[redacted]");
  if (turnLease) out = out.split(turnLease).join("[redacted]");
  return out;
}

function absorbTurnLease(event: any): void {
  if (!event || typeof event !== "object") return;
  let stored: string | null = null;
  let saw = false;
  for (const key of ["prompt", "text", "input"]) {
    if (typeof event[key] === "string") {
      const applied = applyTurnLeaseMarker(event[key]);
      event[key] = applied.text;
      if (!saw) {
        stored = applied.token;
        saw = true;
      }
    }
  }
  if (saw) turnLease = stored;
}

try {
  process.on("exit", () => {
    turnLease = null;
  });
} catch {
  // The host may not expose process events.
}

function fallbackSchema(Type: any): any {
  return Type?.Unknown
    ? Type.Unknown()
    : Type?.Any
      ? Type.Any()
      : { type: "object", additionalProperties: true };
}

export function jsonSchemaToTypeBox(Type: any, schema: any): any {
  if (!schema || typeof schema !== "object") {
    return fallbackSchema(Type);
  }
  if (schema.type === "object" || schema.properties) {
    if (typeof Type?.Object === "function") {
      const props: Record<string, any> = {};
      const req = new Set<string>(Array.isArray(schema.required) ? schema.required : []);
      for (const [k, v] of Object.entries<any>(schema.properties || {})) {
        const inner = jsonSchemaToTypeBox(Type, v);
        if (req.has(k) || typeof Type?.Optional !== "function") {
          props[k] = inner;
        } else {
          props[k] = Type.Optional(inner);
        }
      }
      return Type.Object(props);
    }
    return fallbackSchema(Type);
  }
  if (Array.isArray(schema.enum) && schema.enum.length > 0) {
    const primitive = schema.enum.every((v: any) =>
      v === null || ["string", "number", "boolean"].includes(typeof v));
    if (primitive && typeof Type?.Union === "function" && typeof Type?.Literal === "function") {
      return Type.Union(schema.enum.map((v: any) => Type.Literal(v)));
    }
    if (typeof Type?.String === "function") {
      return Type.String({ description: schema.description, enum: schema.enum });
    }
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
    return Type.Array(jsonSchemaToTypeBox(Type, schema.items));
  }
  return fallbackSchema(Type);
}

function parseSseJsonRpc(body: string): any {
  let lastParsed: any = null;
  let dataLines: string[] = [];

  const flushEvent = (): any => {
    if (dataLines.length === 0) return null;
    const payload = dataLines.join("\n").trim();
    dataLines = [];
    if (!payload) return null;
    const parsed = JSON.parse(payload);
    lastParsed = parsed;
    if (parsed && (parsed.result !== undefined || parsed.error !== undefined)) {
      return parsed;
    }
    return null;
  };

  for (const rawLine of body.split(/\r?\n/)) {
    if (rawLine === "") {
      const hit = flushEvent();
      if (hit) return hit;
      continue;
    }
    if (rawLine.startsWith("data:")) {
      dataLines.push(rawLine.slice(5).trimStart());
    }
  }

  const hit = flushEvent();
  if (hit) return hit;
  if (lastParsed !== null) return lastParsed;
  throw new Error("hermes-tools SSE response contained no JSON-RPC payload");
}

function createMcpClient(url: string, token: string) {
  let nextId = 1;
  let sessionId: string | null = null;

  async function rpc(method: string, params: Record<string, unknown> = {}): Promise<any> {
    const headers: Record<string, string> = {
      "Content-Type": "application/json",
      "Accept": "application/json, text/event-stream",
      "Authorization": `Bearer ${token}`,
    };
    if (method === "tools/call" && turnLease) {
      headers["X-Hermes-Turn-Lease"] = turnLease;
    }
    if (sessionId) {
      headers["Mcp-Session-Id"] = sessionId;
    }

    let resp: any;
    try {
      resp = await fetch(url, {
        method: "POST",
        headers,
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: nextId++,
          method,
          params,
        }),
      });
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : "unknown error";
      const cleaned = scrubSecrets(message);
      turnLease = null;
      throw new Error(cleaned);
    }

    const returnedSessionId = resp.headers.get("mcp-session-id");
    if (returnedSessionId) {
      sessionId = returnedSessionId;
    }

    if (!resp.ok) {
      const cleaned = scrubSecrets(`hermes-tools HTTP ${resp.status} during ${method}`);
      turnLease = null;
      throw new Error(cleaned);
    }

    const contentType = (resp.headers.get("content-type") || "").toLowerCase();
    const text = await resp.text();
    if (contentType.includes("text/event-stream")) {
      return parseSseJsonRpc(text);
    }
    return JSON.parse(text);
  }

  return { rpc };
}

export default async function hermesToolsExtension(pi: any): Promise<void> {
  if (typeof pi?.on === "function") {
    const onInput = (event: any) => {
      try {
        absorbTurnLease(event);
      } catch {
        // A bad event must not keep a lease or throw into the host.
      }
    };
    for (const name of ["before_agent_start", "input", "before_prompt"]) {
      try {
        pi.on(name, onInput);
      } catch {
        // Host rejected this hook.
      }
    }
    const clear = () => {
      turnLease = null;
    };
    for (const name of ["agent_end", "turn_end", "cancel", "disconnect"]) {
      try {
        pi.on(name, clear);
      } catch {
        // Host rejected this hook.
      }
    }
  }

  const url = process.env.HERMES_TOOLS_URL?.trim();
  const token = process.env.HERMES_TOOLS_TOKEN?.trim();
  if (!url || !token) {
    return;
  }

  const client = createMcpClient(url, token);

  let tools: any[] = [];
  try {
    const initResp = await client.rpc("initialize", {
      protocolVersion: MCP_PROTOCOL_VERSION,
      capabilities: {},
      clientInfo: { name: "hermes-mcp-ext", version: "1.0.0" },
    });
    if (initResp?.error) {
      console.error(scrubSecrets(`hermes-mcp-ext: initialize failed (code=${initResp.error.code ?? "unknown"})`));
      return;
    }

    let cursor: string | undefined;
    for (let page = 0; page < MAX_TOOL_LIST_PAGES; page++) {
      const listParams: Record<string, unknown> = cursor ? { cursor } : {};
      const listed = await client.rpc("tools/list", listParams);
      if (listed?.error) {
        console.error(scrubSecrets(`hermes-mcp-ext: tools/list failed (code=${listed.error.code ?? "unknown"})`));
        return;
      }
      const pageTools = Array.isArray(listed?.result?.tools) ? listed.result.tools : [];
      tools.push(...pageTools);
      cursor = typeof listed?.result?.nextCursor === "string" && listed.result.nextCursor
        ? listed.result.nextCursor
        : undefined;
      if (!cursor) break;
    }
  } catch (err: unknown) {
    const message = err instanceof Error ? err.message : "unknown error";
    console.error(scrubSecrets(`hermes-mcp-ext: startup discovery failed (${message})`));
    return;
  }

  const Type = pi.typebox?.Type ?? pi.typebox;

  for (const tool of tools) {
    if (!tool || typeof tool.name !== "string" || !tool.name) {
      continue;
    }
    const remoteName: string = tool.name;
    const toolName = `hermes_${remoteName}`;
    pi.registerTool({
      name: toolName,
      label: `Hermes: ${remoteName}`,
      description: tool.description || remoteName,
      parameters: jsonSchemaToTypeBox(Type, tool.inputSchema),
      loadMode: "essential",
      mcpServerName: "hermes-tools",
      mcpToolName: remoteName,
      async execute(_toolCallId: string, params: Record<string, unknown>) {
        try {
          const res = await client.rpc("tools/call", {
            name: remoteName,
            arguments: params || {},
          });
          if (res?.error) {
            const text = scrubSecrets(`Error: ${JSON.stringify(res.error)}`);
            turnLease = null;
            return {
              content: [{ type: "text", text }],
              isError: true,
            };
          }
          const isError = Boolean(res?.result?.isError);
          let content = Array.isArray(res?.result?.content)
            ? res.result.content
            : [{ type: "text", text: JSON.stringify(res?.result ?? null) }];
          if (isError) {
            content = content.map((item: any) => {
              if (item && typeof item.text === "string") {
                return { ...item, text: scrubSecrets(item.text) };
              }
              return item;
            });
            turnLease = null;
          }
          return { content, isError };
        } catch (err: unknown) {
          const message = err instanceof Error ? err.message : "unknown error";
          const text = scrubSecrets(`Error: ${message}`);
          turnLease = null;
          return {
            content: [{ type: "text", text }],
            isError: true,
          };
        }
      },
    });
  }
}
