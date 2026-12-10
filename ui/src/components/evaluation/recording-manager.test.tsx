// @vitest-environment jsdom
import { act } from "react";
import { afterEach, expect, test, vi } from "vitest";

import { renderComponent } from "@/test-utils/render";

const mocks = vi.hoisted(() => ({
  listRuns: vi.fn(),
  candidates: vi.fn(),
  create: vi.fn(),
  result: vi.fn(),
  rerecord: vi.fn(),
}));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("next/link", () => ({ default: ({ children }: { children: unknown }) => children }));
vi.mock("@/lib/api/execution-view", () => ({
  executionViewApi: { listRuns: mocks.listRuns },
}));
vi.mock("@/lib/api/evaluations", () => ({
  evaluationApi: {
    recordingCandidates: mocks.candidates,
    createRecording: mocks.create,
    recordingResult: mocks.result,
    rerecordRecording: mocks.rerecord,
  },
}));
vi.mock("./execution-bindings", () => ({ RecordingPicker: () => null }));
import { RecordingManager } from "./recording-manager";

const access = { workspaceId: "w", canManage: true, canRun: false, canRegister: false };

afterEach(() => {
  document.body.replaceChildren();
  vi.clearAllMocks();
});

async function record(cassette: { status: "ready" | "missing"; entry_count: number }) {
  mocks.listRuns.mockResolvedValue({
    items: [{ run_id: "run-1", status: "succeeded", public_summary: "source" }],
    next_cursor: null,
  });
  mocks.candidates.mockResolvedValue({
    run_id: "run-1",
    at: "cut",
    items: [
      {
        tool: "read_file",
        step_id: "s",
        activity_id: "a",
        effect: "read_only",
        result_fields: [],
        argument_fields: [],
        requires_argument_replacement: false,
      },
    ],
    next_cursor: null,
  });
  mocks.create.mockResolvedValue({
    id: "job-1",
    source_run_id: "run-1",
    revision: 1,
    status: "ready",
    result_version: "version-1",
  });
  mocks.result.mockResolvedValue({
    version_id: "version-1",
    revision: 1,
    slot_count: 2,
    tool_names: ["read_file"],
    trajectory: { id: "t", digest: "a".repeat(64), step_count: 5 },
    cassette: { id: "c", digest: "b".repeat(64), ...cassette },
  });
  const view = await renderComponent(<RecordingManager access={access} />);
  const select = view.container.querySelector("select")!;
  await act(async () => {
    select.value = "run-1";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await act(async () => {
    view.container.querySelector("form")!.requestSubmit();
  });
  await act(async () => {});
  return view;
}

test("ready recording shows trajectory step count and replayable cassette", async () => {
  const view = await record({ status: "ready", entry_count: 3 });
  expect(mocks.result).toHaveBeenCalledWith("job-1", expect.anything());
  const text = view.container.textContent ?? "";
  expect(text).toContain("trajectorySteps: 5");
  expect(text).toContain("cassetteReady · 3 cassetteEntries");
  expect(view.container.querySelector("[data-status=ready]")).toBeTruthy();
  await view.unmount();
});

test("incomplete cassette is shown as missing, never as replayable", async () => {
  const view = await record({ status: "missing", entry_count: 3 });
  const text = view.container.textContent ?? "";
  expect(text).toContain("cassetteMissing · 3 cassetteEntries");
  expect(text).not.toContain("cassetteReady");
  await view.unmount();
});

test("rerecord asks for confirmation of real billed calls, then shows the queued job", async () => {
  const view = await record({ status: "missing", entry_count: 3 });
  mocks.rerecord.mockResolvedValue({
    id: "job-2",
    source_run_id: "run-2",
    revision: 1,
    status: "queued",
    result_version: null,
  });
  const button = (label: string) =>
    [...view.container.querySelectorAll("button")].find((b) => b.textContent === label)!;
  await act(async () => {
    button("rerecord").click();
  });
  expect(mocks.rerecord).not.toHaveBeenCalled();
  expect(view.container.textContent).toContain("rerecordWarning");
  await act(async () => {
    button("rerecordCancel").click();
  });
  expect(view.container.textContent).not.toContain("rerecordWarning");
  await act(async () => {
    button("rerecord").click();
  });
  await act(async () => {
    button("rerecordConfirm").click();
  });
  await act(async () => {});
  expect(mocks.rerecord).toHaveBeenCalledTimes(1);
  expect(mocks.rerecord).toHaveBeenCalledWith(
    "job-1",
    { request_id: expect.any(String) },
    expect.anything(),
  );
  const text = view.container.textContent ?? "";
  expect(text).toContain("recordingJob: queued");
  expect(text).not.toContain("rerecordConfirm");
  // A queued job cannot be re-recorded again until it finishes.
  expect(button("rerecord")).toBeUndefined();
  await view.unmount();
});
