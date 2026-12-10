// @vitest-environment jsdom
import { act } from "react";
import { afterEach, expect, test, vi } from "vitest";

import { type ApprovalInboxItem, approvalsApi, groupApprovalBatches } from "@/lib/api/approvals";

import { renderComponent } from "@/test-utils/render";

import { ApprovalBatchCard } from "./approval-batch-card";
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));

const item = (index: number, batch_id: string | null = "batch-1"): ApprovalInboxItem => ({
  approval_id: `approval-${index}`,
  run_id: "run-1",
  source_entity_type: "session",
  source_entity_id: "s",
  status: "pending",
  approval_kind: "tool_effect",
  subject_activity_id: `activity-${index}`,
  subject_label: `write_${index}`,
  risk_summary: `risk ${index}`,
  decision: null,
  decided_at: null,
  decided_by_user_id: null,
  requested_at: "now",
  batch_id,
  invocation_id: `invocation-${index}`,
  subject_digest: String(index).repeat(64),
  matched_policy_ids: [],
  preview_status: "none",
  preview_changed: false,
  credential_scopes: [],
});
const batch = () => groupApprovalBatches([item(0), item(1), item(2)])[0]!;
const buttons = (root: HTMLElement, label: string) =>
  Array.from(root.querySelectorAll("button")).filter((b) => b.textContent === label);
const click = (element: Element) =>
  act(async () => {
    (element as HTMLElement).click();
  });
afterEach(() => vi.restoreAllMocks());

test("groups inbox items by batch_id in first-seen order and leaves single approvals out", () => {
  const groups = groupApprovalBatches([item(0, "b"), item(1, null), item(2, "a"), item(3, "b")]);
  expect(groups.map((group) => [group.batchId, group.items.map((i) => i.approval_id)])).toEqual([
    ["b", ["approval-0", "approval-3"]],
    ["a", ["approval-2"]],
  ]);
});

test("approve all only fills per-item choices; nothing is sent until submit", async () => {
  const decide = vi.spyOn(approvalsApi, "decideBatch").mockResolvedValue({
    run_id: "run-1",
    batch_id: "batch-1",
    results: [0, 1, 2].map((index) => ({
      invocation_id: `invocation-${index}`,
      approval_id: `approval-${index}`,
      status: "applied" as const,
    })),
  });
  const r = await renderComponent(<ApprovalBatchCard batch={batch()} />);
  const submit = buttons(r.container, "submit")[0]!;
  expect(submit.hasAttribute("disabled")).toBe(true);
  await click(buttons(r.container, "approveAll")[0]!);
  expect(decide).not.toHaveBeenCalled();
  expect(buttons(r.container, "approve").map((b) => b.getAttribute("aria-checked"))).toEqual([
    "true",
    "true",
    "true",
  ]);
  // A per-item choice still overrides the bulk fill.
  await click(buttons(r.container, "reject")[1]!);
  await click(buttons(r.container, "submit")[0]!);
  expect(decide).toHaveBeenCalledTimes(1);
  expect(decide).toHaveBeenCalledWith("batch-1", [
    {
      invocation_id: "invocation-0",
      expected_subject_digest: "0".repeat(64),
      decision: "approved",
      feedback: "",
    },
    {
      invocation_id: "invocation-1",
      expected_subject_digest: "1".repeat(64),
      decision: "rejected",
      feedback: "",
    },
    {
      invocation_id: "invocation-2",
      expected_subject_digest: "2".repeat(64),
      decision: "approved",
      feedback: "",
    },
  ]);
  expect(r.container.textContent).toContain("result.applied");
  expect(buttons(r.container, "submit")).toHaveLength(0);
  await r.unmount();
});

test("declined with feedback requires a note and each item shows its own result", async () => {
  const decide = vi.spyOn(approvalsApi, "decideBatch").mockResolvedValue({
    run_id: "run-1",
    batch_id: "batch-1",
    results: [
      { invocation_id: "invocation-0", approval_id: "approval-0", status: "applied" },
      { invocation_id: "invocation-1", approval_id: "approval-1", status: "subject_changed" },
      { invocation_id: "invocation-2", approval_id: null, status: "not_pending" },
    ],
  });
  const onDecided = vi.fn();
  const r = await renderComponent(<ApprovalBatchCard batch={batch()} onDecided={onDecided} />);
  await click(buttons(r.container, "rejectAll")[0]!);
  await click(buttons(r.container, "decline")[0]!);
  expect(buttons(r.container, "submit")[0]!.hasAttribute("disabled")).toBe(true);
  const note = r.container.querySelector("textarea")!;
  await act(async () => {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!;
    setter.call(note, "Use the staging endpoint");
    note.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await click(buttons(r.container, "submit")[0]!);
  expect(decide.mock.calls[0]![1][0]).toEqual({
    invocation_id: "invocation-0",
    expected_subject_digest: "0".repeat(64),
    decision: "declined_with_feedback",
    feedback: "Use the staging endpoint",
  });
  expect(onDecided).toHaveBeenCalledTimes(1);
  const text = r.container.textContent ?? "";
  expect(text).toContain("result.applied");
  expect(text).toContain("result.subjectChanged");
  expect(text).toContain("result.notPending");
  await r.unmount();
});

test("a disabled card offers no decision", async () => {
  const r = await renderComponent(<ApprovalBatchCard batch={batch()} disabled />);
  expect(
    Array.from(r.container.querySelectorAll("button")).every((b) => b.hasAttribute("disabled")),
  ).toBe(true);
  await r.unmount();
});
