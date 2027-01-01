import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { JSDOM } from "jsdom";
import React, { act } from "react";

const dom = new JSDOM("<!doctype html><body></body>", { url: "http://localhost" });
globalThis.window = dom.window;
globalThis.document = dom.window.document;
globalThis.IS_REACT_ACT_ENVIRONMENT = true;
const { createRoot } = await import("react-dom/client");
const { outputFiles } = await build({
  stdin: {
    contents: 'export * from "./src/views/OverviewView"; export * from "./src/views/RecordsView";',
    resolveDir: fileURLToPath(new URL("..", import.meta.url)),
  },
  bundle: true, write: false, format: "esm", jsx: "automatic",
  define: { "import.meta.env.DEV": "false" },
  plugins: [{ name: "shared-dependencies", setup(build) {
    build.onResolve({ filter: /^(react|react\/jsx-runtime|recharts)$/ }, ({ path }) =>
      ({ path: import.meta.resolve(path), external: true }));
  } }],
});
const { RecordsView, OverviewView } = await import(
  "data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64")
);

test("overview limits visible rows and records keeps all plugin groups including legacy", async () => {
  const groups = ["<core>", "<legacy>", ...Array.from({ length: 10 }, (_, i) => "plugin_" + i)]
    .map((key, i) => ({
      key, count: 1, token_input_other: 1, token_input_cached: 3, token_output: 1,
      tokens: 5, pct: 8.3, cost: 1, cost_pct: 8.3, cache_hit_rate: i === 1 ? null : 75,
    }));
  const queries = [];
  window.AstrBotPluginPage = {
    async apiGet(endpoint, params) {
      if (endpoint === "overview") return { cost_by_plugin: groups };
      if (endpoint === "records/aggregate") {
        queries.push(params);
        return { by: params.by, groups: params.by === "plugin" ? groups : [] };
      }
      return endpoint === "records" || endpoint === "alerts" ? [] : {};
    },
  };
  const container = document.createElement("div");
  const root = createRoot(container);
  try {
    await act(async () => {
      root.render(React.createElement(OverviewView, { window: "daily", refreshNonce: 0, colors: {} }));
    });
    assert.equal(container.querySelectorAll("tbody tr").length, 10);
    assert.match(container.textContent, /核心对话/);
    assert.match(container.textContent, /旧版未归属/);
    assert.match(container.textContent, /75\.0%/);
    assert.match(container.textContent, /—/);
    await act(async () => { root.render(React.createElement(RecordsView, { refreshNonce: 0 })); });
    const button = [...container.querySelectorAll("button")].find(b => b.textContent === "按插件");
    await act(async () => { button.click(); });
    assert.equal(queries.at(-1).by, "plugin");
    assert.equal(queries.at(-1).start, queries[0].start);
    assert.equal(container.querySelectorAll(".agg-panel tbody tr").length, groups.length);
    assert.match(container.textContent, /plugin_9/);
    assert.match(container.textContent, /75\.0%/);
  } finally {
    await act(async () => { root.unmount(); });
  }
});
