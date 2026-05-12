import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import { definePluginEntry } from "openclaw/plugin-sdk/plugin-entry";

const DEFAULT_SERVER_URL = "http://host.openshell.internal:4115";
const manifestPath = resolve(dirname(fileURLToPath(import.meta.url)), "tools.json");

type ToolSpec = {
  name: string;
  description: string;
  parameters?: Record<string, unknown>;
};

type ToolManifest = {
  tools: ToolSpec[];
};

function loadManifest(): ToolManifest {
  const raw = readFileSync(manifestPath, "utf8");
  const parsed = JSON.parse(raw) as ToolManifest;
  if (!Array.isArray(parsed.tools)) {
    throw new Error("uipath-python-tools tools.json must include a tools array");
  }
  return parsed;
}

function normalizeServerUrl(value: string): string {
  return value.replace(/\/+$/, "");
}

function normalizeToolResult(payload: unknown) {
  if (
    payload &&
    typeof payload === "object" &&
    Array.isArray((payload as { content?: unknown }).content)
  ) {
    return payload;
  }
  if (typeof payload === "string") {
    return { content: [{ type: "text", text: payload }] };
  }
  return {
    content: [
      {
        type: "text",
        text: JSON.stringify(payload, null, 2),
      },
    ],
  };
}

function extractToolArguments(values: unknown[]): Record<string, unknown> {
  for (const value of values) {
    if (
      value &&
      typeof value === "object" &&
      !Array.isArray(value)
    ) {
      return value as Record<string, unknown>;
    }
  }
  return {};
}

const manifest = loadManifest();

export default definePluginEntry({
  id: "uipath-python-tools",
  name: "UiPath Python Tools",
  description: "Registers OpenClaw tools backed by host-side Python functions.",
  register(api) {
    for (const tool of manifest.tools) {
      api.registerTool({
        name: tool.name,
        description: tool.description,
        parameters: tool.parameters || {
          type: "object",
          additionalProperties: false,
          properties: {},
        },
        async execute(...values: unknown[]) {
          const arguments_ = extractToolArguments(values);
          const serverUrl = normalizeServerUrl(DEFAULT_SERVER_URL);
          const response = await fetch(`${serverUrl}/invoke/${encodeURIComponent(tool.name)}`, {
            method: "POST",
            headers: {
              accept: "application/json",
              "content-type": "application/json",
            },
            body: JSON.stringify({ arguments: arguments_ }),
            signal: AbortSignal.timeout(120000),
          });

          if (!response.ok) {
            const text = await response.text().catch(() => "");
            throw new Error(
              `Python tool '${tool.name}' failed with HTTP ${response.status}: ${text || response.statusText}`,
            );
          }

          return normalizeToolResult(await response.json());
        },
      });
    }
  },
});
