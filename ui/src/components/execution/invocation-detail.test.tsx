// @vitest-environment jsdom
import { expect, test, vi } from "vitest";

import type { StepView } from "@/lib/api/types/execution-view";

import { renderComponent } from "@/test-utils/render";

import { InvocationDetail } from "./invocation-detail";

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));

test("no-send approval drift shows exact frozen subject with no approval reuse action", async () => {
  const step: StepView = {
    step_id: "step",
    relationship: "direct",
    schema_version: 1,
    run_id: "run",
    kind: "tool",
    status: "failed",
    projection_revision: 4,
    completeness: { state: "complete", missing_fields: [], missing_intervals: [] },
    tool_name: "scale_workload",
    end_reason: "TOOL_CONTRACT_CHANGED",
    contract_drift: {
      reason: "contract_changed",
      subject_digest: "a".repeat(64),
      tool_name: "scale_workload",
    },
  };
  const r = await renderComponent(<InvocationDetail detail={step} />);
  expect(r.container.querySelector('[role="alert"]')?.textContent).toContain("contractDrift");
  expect(r.container.textContent).toContain("a".repeat(64));
  expect(r.container.querySelector("button")).toBeNull();
  await r.unmount();
});

test("model step shows latency and tokens with unknown for missing values", async () => {
  const step: StepView = {
    step_id: "m",
    relationship: "direct",
    schema_version: 1,
    run_id: "run",
    kind: "model",
    status: "completed",
    projection_revision: 1,
    completeness: { state: "complete", missing_fields: [], missing_intervals: [] },
    latency: { queue_wait_ms: 0, ttft_ms: null, stream_ms: 9, total_ms: 10 },
    tokens: { input: 5, output: null, cache_read: 0, cache_write: null },
  };
  const r = await renderComponent(<InvocationDetail detail={step} />);
  const text = (selector: string) => r.container.querySelector(selector)?.textContent;
  expect(text('[data-latency="queue_wait_ms"]')).toBe("milliseconds");
  expect(text('[data-latency="ttft_ms"]')).toBe("unknownValue");
  expect(text('[data-tokens="input"]')).toBe("5");
  expect(text('[data-tokens="output"]')).toBe("unknownValue");
  expect(text('[data-tokens="cache_read"]')).toBe("0");
  await r.unmount();
});
