// @vitest-environment jsdom
import { act } from "react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { executionViewApi } from "@/lib/api/execution-view";
import { ApiError } from "@/lib/api/fetch";
import type { RunDelegation } from "@/lib/api/types/execution-view";

import { renderComponent } from "@/test-utils/render";

import { DelegationPanel, ExecutionDelegations } from "./delegation-panel";

vi.mock("next-intl", () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
}));
vi.mock("@/providers/auth-provider", () => ({
  useAuth: () => ({ user: { id: "owner" }, loading: false }),
}));
vi.mock("@/providers/client-data-provider", () => ({
  useClientDataScope: () => ({ scope: { userId: "owner", workspaceId: "team" }, scopeRevision: 1 }),
}));

const delegation = (overrides: Partial<RunDelegation> = {}): RunDelegation => ({
  delegation_id: "d-1",
  root_run_id: "parent",
  parent_run_id: "parent",
  child_run_id: "child-1",
  invocation_id: "i-1",
  brief: "Find fact 3.",
  budget_fraction: 0.25,
  status: "completed",
  child_status: "completed",
  started_at: "2026-12-03T01:00:00Z",
  finished_at: "2026-12-03T01:01:00Z",
  failure_code: null,
  replayed: false,
  ...overrides,
});

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

test("delegation panel links each child run with its status and brief", async () => {
  const read = vi.spyOn(executionViewApi, "getRunDelegations").mockResolvedValue({
    items: [
      delegation(),
      delegation({
        delegation_id: "d-2",
        child_run_id: "child-2",
        status: "unknown",
        child_status: "cancelled",
        failure_code: null,
        brief: "Write the report once.",
      }),
    ],
  });
  const view = await renderComponent(<DelegationPanel runId="parent" workspaceId="team" />);
  await act(async () => vi.advanceTimersByTimeAsync(0));

  const links = [...view.container.querySelectorAll("a")].map((a) => a.getAttribute("href"));
  expect(links).toEqual(["/runs/child-1", "/runs/child-2"]);
  const items = [...view.container.querySelectorAll("li")];
  expect(items.map((li) => li.dataset.status)).toEqual(["completed", "unknown"]);
  expect(items[0].textContent).toContain("Find fact 3.");
  expect(items[0].textContent).toContain('childStatus:{"status":"childStatusLabel.completed"}');
  expect(items[1].textContent).toContain("status.unknown");
  expect(items[1].textContent).toContain('childStatus:{"status":"childStatusLabel.cancelled"}');
  expect(read.mock.calls[0][1]?.workspaceId).toBe("team");
  // Every child is terminal: no further polling.
  await act(async () => vi.advanceTimersByTimeAsync(30000));
  expect(read).toHaveBeenCalledTimes(1);
  await view.unmount();
});

test("a running child is polled until it settles", async () => {
  const read = vi
    .spyOn(executionViewApi, "getRunDelegations")
    .mockResolvedValueOnce({ items: [delegation({ status: "started", child_status: "running" })] })
    .mockResolvedValue({
      items: [delegation({ status: "failed", child_status: "failed", failure_code: "X" })],
    });
  const view = await renderComponent(<DelegationPanel runId="parent" workspaceId="team" />);
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(view.container.textContent).toContain("status.started");
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(view.container.textContent).toContain("status.failed");
  expect(view.container.textContent).toContain('failure:{"code":"X"}');
  await act(async () => vi.advanceTimersByTimeAsync(30000));
  expect(read).toHaveBeenCalledTimes(2);
  await view.unmount();
});

test("no delegations renders nothing; another run's rows are never shown", async () => {
  vi.spyOn(executionViewApi, "getRunDelegations").mockResolvedValue({
    items: [delegation({ parent_run_id: "other" })],
  });
  const view = await renderComponent(<DelegationPanel runId="parent" workspaceId="team" />);
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(view.container.textContent).toBe("");
  await view.unmount();
});

test("a hidden run stops polling; a transient failure retries", async () => {
  const read = vi
    .spyOn(executionViewApi, "getRunDelegations")
    .mockRejectedValueOnce(new Error("network"))
    .mockRejectedValue(new ApiError(404, "not_found", { code: "not_found" }));
  const view = await renderComponent(<DelegationPanel runId="parent" workspaceId="team" />);
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(view.container.textContent).toBe("loadFailed");
  await act(async () => vi.advanceTimersByTimeAsync(5000));
  expect(view.container.textContent).toBe("");
  await act(async () => vi.advanceTimersByTimeAsync(30000));
  expect(read).toHaveBeenCalledTimes(2);
  await view.unmount();
});

test("historical (as-of) views do not read the live projection", async () => {
  const read = vi.spyOn(executionViewApi, "getRunDelegations");
  const view = await renderComponent(<ExecutionDelegations runId="parent" historical />);
  expect(view.container.textContent).toBe("");
  expect(read).not.toHaveBeenCalled();
  await view.unmount();
});

test("a replayed delegation is labelled and never links a child run", async () => {
  vi.spyOn(executionViewApi, "getRunDelegations").mockResolvedValue({
    items: [delegation({ replayed: true, child_status: null })],
  });
  const view = await renderComponent(<DelegationPanel runId="parent" workspaceId="team" />);
  await act(async () => vi.advanceTimersByTimeAsync(0));
  expect(view.container.querySelector("a")).toBeNull();
  expect(view.container.textContent).toContain("replayed");
  expect(view.container.textContent).not.toContain("childPending");
  await view.unmount();
});
