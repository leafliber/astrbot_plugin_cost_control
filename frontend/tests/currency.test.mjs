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
  entryPoints: [fileURLToPath(new URL("../src/App.tsx", import.meta.url))],
  bundle: true, write: false, format: "esm", jsx: "automatic",
  define: { "import.meta.env.DEV": "false" },
  plugins: [{ name: "shared-dependencies", setup(build) {
    build.onResolve({ filter: /^(react|react\/jsx-runtime|recharts)$/ }, ({ path }) =>
      ({ path: import.meta.resolve(path), external: true }));
  } }],
});
const { App } = await import(
  "data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64")
);

async function mountDashboard(t, bridge) {
  window.AstrBotPluginView = { ready: async () => ({}), ...bridge };
  const container = document.createElement("div");
  const root = createRoot(container);
  t.after(async () => {
    await act(async () => { root.unmount(); });
    delete window.AstrBotPluginView;
  });
  await act(async () => { root.render(React.createElement(App)); });
  const openTab = (label) => act(async () => {
    [...container.querySelectorAll(".tab")].find((tab) => tab.textContent === label).click();
  });
  return { container, openTab };
}

test("dashboard distinguishes the main currency from each budget's input currency", async (t) => {
  let resolveConfig;
  const config = new Promise((resolve) => { resolveConfig = resolve; });
  const cost = { used: 35, limit: 70, ratio: 50, exceeded: false };
  const { container, openTab } = await mountDashboard(t, {
    async apiGet(endpoint) {
      if (endpoint === "config") return config;
      if (endpoint === "overview") return { cost: 35 };
      if (endpoint === "alerts") return [];
      if (endpoint === "pricing") return {
        currency_symbol: "CNY",
        unpriced: [{ provider_id: "p", provider_model: "m", tokens: 10 }],
      };
      if (endpoint === "budgets") return {
        currency_symbol: "CNY",
        limits_cost: { global_daily: 70, global_monthly: 10 },
        limits_cost_currency: { global_monthly: "USD" },
        dimensions: { global_daily: { cost }, global_monthly: { cost } },
        overrides: [{
          target_type: "umo", target_value: "s", enabled: true, on_exceeded: "stop",
          cost_currency: "USD", cost_limit: 10, current: { cost },
        }],
      };
      return {};
    },
  });
  // The overview is already rendered when the slower config request completes.
  await act(async () => { resolveConfig({ currency_symbol: "CNY" }); });
  assert.equal(container.querySelector(".card .value").textContent, "¥35.0000");

  await openTab("预算");
  const [daily, monthly] = container.querySelectorAll(".budget-table tbody tr");
  const inputSymbol = (row) => row.querySelector("td:last-child .budget-cell span").textContent;
  assert.equal(inputSymbol(daily), "¥");
  assert.equal(inputSymbol(monthly), "$");
  assert.equal(monthly.querySelector("td:last-child .budget-cell-used").textContent, "¥35.0000 / ¥70.0000");
  assert.equal(container.querySelector(".ov-stat span:last-child").textContent, "¥35.0000 / ¥70.0000");

  await openTab("定价");
  assert.equal(container.querySelector(".alert-body strong").textContent, "¥0");
});

test("saving a second currency change back to the original updates the overview", async (t) => {
  t.mock.timers.enable({ apis: ["setTimeout"] });
  const saved = [];
  const { container, openTab } = await mountDashboard(t, {
    async apiGet(endpoint) {
      if (endpoint === "config") return { currency_symbol: saved.at(-1) ?? "EUR" };
      if (endpoint === "overview") return { cost: 5 };
      if (endpoint === "alerts") return [];
      return {};
    },
    async apiPost(endpoint, body) {
      assert.equal(endpoint, "actions/save_config");
      saved.push(body.currency_symbol);
      return { success: true, data: {} };
    },
  });
  await openTab("设置");
  const select = container.querySelector('option[value="EUR"]').closest("select");
  for (const code of ["CNY", "EUR"]) {
    act(() => {
      select.value = code;
      select.dispatchEvent(new window.Event("change", { bubbles: true }));
    });
    await act(async () => { t.mock.timers.tick(1000); });
  }
  assert.deepEqual(saved, ["CNY", "EUR"]);
  await openTab("总览");
  assert.equal(container.querySelector(".card .value").textContent, "€5.0000");
});
