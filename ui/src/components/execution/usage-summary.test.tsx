// @vitest-environment jsdom
import { expect, test, vi } from "vitest";

import { renderComponent } from "@/test-utils/render";

import { ExecutionUsageSummary } from "./usage-summary";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: { amount: string }) =>
    key === "amountUsd" ? `${values?.amount} USD` : key,
}));
test("main and summary costs retain separate counts and unknown calls", async () => {
  const counts = {
    calls: 1,
    known_input_count: 10,
    known_output_count: 2,
    unknown_usage_calls: 0,
    unknown_cost_calls: 0,
    known_cost_usd: "0.000000123",
  };
  const summary = { ...counts, calls: 3, known_cost_usd: "0.001", unknown_cost_calls: 2 };
  const view = await renderComponent(
    <ExecutionUsageSummary
      usage={{
        production: {
          ...counts,
          calls: 4,
          groups: { main_answer: counts, context_summary: summary },
        },
      }}
    />,
  );
  expect(view.container.querySelector('[data-usage-kind="main_answer"]')?.textContent).toContain(
    "0.000000123 USD",
  );
  const cells = view.container.querySelectorAll('[data-usage-kind="context_summary"] td');
  expect(
    [...cells].map((cell) => cell.textContent).filter((_, i) => [0, 5, 6].includes(i)),
  ).toEqual(["3", "0.001 USD", "2"]);
  expect(view.container.textContent).toContain("knownOnly");
  await view.unmount();
});
test("older usage cuts do not invent summary attribution", async () => {
  const view = await renderComponent(
    <ExecutionUsageSummary
      usage={{
        production: {
          calls: 1,
          known_input_count: 0,
          known_output_count: 0,
          unknown_usage_calls: 1,
          unknown_cost_calls: 1,
          known_cost_usd: "0",
        },
      }}
    />,
  );
  expect(view.container.querySelector('[data-usage-kind="other"]')).not.toBeNull();
  expect(view.container.querySelector('[data-usage-kind="context_summary"]')).toBeNull();
  await view.unmount();
});

const base = {
  calls: 2,
  known_input_count: 0,
  known_output_count: 0,
  unknown_usage_calls: 0,
  unknown_cost_calls: 0,
  known_cost_usd: "0",
};
test("renders four token columns, unknown instead of zero, model rows and replay badge", async () => {
  const group = {
    ...base,
    tokens: { input: 100, output: 20, cache_read: 60, cache_write: null },
    latency: { queue_wait_ms: 5, ttft_ms: null, stream_ms: 7, total_ms: 12 },
    replayed_calls: 1,
  };
  const view = await renderComponent(
    <ExecutionUsageSummary
      runId="r1"
      usage={{
        production: {
          ...group,
          by_model: { "gpt-x": { ...base, tokens: { input: 0, output: 3 } } },
        },
      }}
    />,
  );
  const row = view.container.querySelector('[data-usage-kind="other"]')!;
  expect([...row.querySelectorAll("td")].slice(1, 5).map((c) => c.textContent)).toEqual([
    "100",
    "20",
    "60",
    "unknownValue",
  ]);
  expect(row.textContent).toContain("ttft_ms unknownValue");
  expect(row.querySelector("[data-usage-replayed]")).not.toBeNull();
  const model = view.container.querySelector('[data-usage-model="gpt-x"]')!;
  expect([...model.querySelectorAll("td")].slice(1, 5).map((c) => c.textContent)).toEqual([
    "0",
    "3",
    "unknownValue",
    "unknownValue",
  ]);
  expect(model.querySelector("[data-usage-replayed]")).toBeNull();
  const link = [...view.container.querySelectorAll("a")].find((a) =>
    /calls/i.test(a.textContent ?? ""),
  )!;
  expect(link).toBeDefined();
  expect(link.getAttribute("href")).toContain("kind=model");
  expect(link.getAttribute("href")).toContain("run=r1");
  await view.unmount();
});
