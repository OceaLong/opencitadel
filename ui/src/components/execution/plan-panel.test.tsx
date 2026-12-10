// @vitest-environment jsdom
import { act } from "react";
import { afterEach, expect, test, vi } from "vitest";

import { executionViewApi } from "@/lib/api/execution-view";
import { ApiError } from "@/lib/api/fetch";
import type { RunPlan } from "@/lib/api/types/execution-view";

import { renderComponent } from "@/test-utils/render";

import { PlanPanel } from "./plan-panel";

vi.mock("next-intl", () => ({
  useLocale: () => "zh",
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
}));

const plan = (overrides: Partial<RunPlan> = {}): RunPlan => ({
  plan_id: "plan-1",
  version: 2,
  items: [
    { item_id: "a", title: "Collect facts", status: "done", note: "3 sources", depends_on: [] },
    { item_id: "b", title: "Draft report", status: "pending", note: null, depends_on: ["a"] },
  ],
  history: [
    {
      version: 1,
      digest: "1".repeat(64),
      round_index: 0,
      recorded_at: "2026-12-03T01:00:00Z",
      kind: "write",
      changes: [
        { item_id: "a", title: "Collect facts", status: "pending" },
        { item_id: "b", title: "Draft report", status: "pending" },
      ],
    },
    {
      version: 2,
      digest: "2".repeat(64),
      round_index: 1,
      recorded_at: "2026-12-03T01:01:00Z",
      kind: "update",
      changes: [{ item_id: "a", title: "Collect facts", status: "done" }],
    },
  ],
  truncated: 0,
  ...overrides,
});

afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

test("renders version timeline from formal events", async () => {
  const read = vi.spyOn(executionViewApi, "getRunPlan").mockResolvedValue(plan());
  const { container, root } = await renderComponent(
    <PlanPanel runId="run-1" workspaceId="team" revision={4} />,
  );
  expect(read).toHaveBeenCalledWith(
    "run-1",
    expect.objectContaining({ workspaceId: "team", skipErrorHandler: true }),
  );
  const section = container.querySelector("[data-plan-panel]");
  expect(section?.textContent).toContain('title:{"version":2}');
  const items = [...container.querySelectorAll("[data-plan-item]")];
  expect(items.map((item) => item.getAttribute("data-status"))).toEqual(["done", "pending"]);
  expect(items[0].textContent).toContain("Collect facts");
  expect(items[0].textContent).toContain("3 sources");
  expect(items[1].textContent).toContain('dependsOn:{"items":"a"}');
  const versions = [...container.querySelectorAll("[data-plan-version]")];
  expect(versions.map((entry) => entry.getAttribute("data-plan-version"))).toEqual(["2", "1"]);
  expect(versions[0].textContent).toContain('version:{"version":2,"round":1}');
  expect(versions[0].textContent).toContain("kind.update");
  expect(versions[0].textContent).toContain("Collect facts");
  expect(versions[0].textContent).toContain("status.done");
  expect(versions[1].textContent).toContain("kind.write");
  // Dates follow the active locale.
  const time = versions[0].querySelector("time");
  expect(time?.getAttribute("dateTime")).toBe("2026-12-03T01:01:00Z");
  expect(time?.textContent).toBe(
    new Intl.DateTimeFormat("zh", { dateStyle: "short", timeStyle: "medium" }).format(
      new Date("2026-12-03T01:01:00Z"),
    ),
  );

  // A live revision (new formal events) refetches: the next version shows up.
  read.mockResolvedValue(
    plan({
      version: 3,
      history: [
        ...plan().history,
        {
          version: 3,
          digest: "3".repeat(64),
          round_index: 2,
          recorded_at: "2026-12-03T01:02:00Z",
          kind: "update",
          changes: [{ item_id: "b", title: "Draft report", status: "in_progress" }],
        },
      ],
    }),
  );
  await act(async () => {
    root.render(<PlanPanel runId="run-1" workspaceId="team" revision={5} />);
  });
  expect(read).toHaveBeenCalledTimes(2);
  expect(
    [...container.querySelectorAll("[data-plan-version]")].map((entry) =>
      entry.getAttribute("data-plan-version"),
    ),
  ).toEqual(["3", "2", "1"]);
});

test("plan panel stays hidden without a recorded plan or when the read fails", async () => {
  vi.spyOn(executionViewApi, "getRunPlan").mockResolvedValue(
    plan({ plan_id: null, version: 0, items: [], history: [] }),
  );
  const empty = await renderComponent(<PlanPanel runId="run-1" workspaceId="team" revision={1} />);
  expect(empty.container.querySelector("[data-plan-panel]")).toBeNull();
  vi.spyOn(executionViewApi, "getRunPlan").mockRejectedValue(new ApiError(403, "denied"));
  const denied = await renderComponent(<PlanPanel runId="run-1" workspaceId="team" revision={1} />);
  expect(denied.container.querySelector("[data-plan-panel]")).toBeNull();
});

test("plan panel never shows another run's plan after navigation", async () => {
  let resolve: (value: RunPlan) => void = () => {};
  vi.spyOn(executionViewApi, "getRunPlan")
    .mockResolvedValueOnce(plan())
    .mockImplementationOnce(() => new Promise((done) => (resolve = done)));
  const { container, root } = await renderComponent(
    <PlanPanel runId="run-1" workspaceId="team" revision={1} />,
  );
  expect(container.querySelector("[data-plan-panel]")).not.toBeNull();
  await act(async () => {
    root.render(<PlanPanel runId="run-2" workspaceId="team" revision={1} />);
  });
  expect(container.querySelector("[data-plan-panel]")).toBeNull();
  await act(async () => resolve(plan({ version: 7 })));
  expect(container.querySelector("[data-plan-panel]")?.textContent).toContain(
    'title:{"version":7}',
  );
});

test("a failed refetch keeps the last plan shown", async () => {
  const read = vi.spyOn(executionViewApi, "getRunPlan").mockResolvedValueOnce(plan());
  const { container, root } = await renderComponent(
    <PlanPanel runId="run-1" workspaceId="team" revision={1} />,
  );
  read.mockRejectedValueOnce(new ApiError(503, "unavailable"));
  await act(async () => {
    root.render(<PlanPanel runId="run-1" workspaceId="team" revision={2} />);
  });
  expect(read).toHaveBeenCalledTimes(2);
  expect(container.querySelector("[data-plan-panel]")?.textContent).toContain(
    'title:{"version":2}',
  );
});
