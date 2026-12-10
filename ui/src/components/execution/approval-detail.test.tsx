// @vitest-environment jsdom
import { act } from "react";
import { afterEach, expect, test, vi } from "vitest";

import { type ApprovalInboxItem, approvalsApi } from "@/lib/api/approvals";

import { renderComponent } from "@/test-utils/render";

import { ApprovalDetail } from "./approval-detail";
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
const value = (approval_id = "a"): ApprovalInboxItem => ({
  approval_id,
  run_id: "r",
  source_entity_type: "session",
  source_entity_id: "s",
  status: "pending",
  approval_kind: "tool",
  subject_activity_id: "activity-a",
  subject_label: "target A",
  risk_summary: "risk A",
  decision: null,
  decided_at: null,
  decided_by_user_id: null,
  requested_at: "now",
  matched_policy_ids: [],
  preview_status: "none",
  preview_changed: false,
  credential_scopes: [],
});
afterEach(() => vi.restoreAllMocks());
test("approval shows the final frozen intent preview without inventing hidden values", async () => {
  const r = await renderComponent(
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        status: "pending",
        subject_digest: "a".repeat(64),
        public_preview: {
          arguments_json: '{"namespace":"prod","password":"[redacted]"}',
          redacted: true,
        },
      }}
      runId="r"
      workspaceId="w"
      onRevoked={() => {}}
    />,
  );
  expect(r.container.textContent).toContain("prod");
  expect(r.container.textContent).toContain("a".repeat(64));
  expect(r.container.querySelector('[role="status"]')?.textContent).toContain("redacted");
  expect(r.container.querySelector("button")).toBeNull();
  await r.unmount();
});
test("detail approval uses its exact ID and subject, independently of the latest conversation approval", async () => {
  vi.spyOn(approvalsApi, "list").mockResolvedValue({
    items: [value("b"), value()],
    limit: 200,
    offset: 0,
  });
  const decide = vi.fn();
  const r = await renderComponent(
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        approval_kind: "tool",
        status: "pending",
      }}
      runId="r"
      workspaceId="w"
      context={{ sessionId: "s", allowed: true, decide, results: {}, ask: null }}
      onRevoked={() => {}}
    />,
  );
  expect(r.container.textContent).toContain("target A");
  expect(r.container.textContent).toContain("risk A");
  await act(async () =>
    Array.from(r.container.querySelectorAll("button"))
      .find((b) => b.textContent === "approve")!
      .click(),
  );
  expect(decide).toHaveBeenCalledWith("a", "approved", "", "activity-a");
  await r.unmount();
});
test("historical approval never reads current risk or exposes commands", async () => {
  const list = vi.spyOn(approvalsApi, "list");
  const r = await renderComponent(
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        approval_kind: "tool",
        status: "pending",
      }}
      runId="r"
      workspaceId="w"
      onRevoked={() => {}}
    />,
  );
  expect(list).not.toHaveBeenCalled();
  expect(r.container.querySelector("button")).toBeNull();
  expect(r.container.textContent).toContain("a");
  await r.unmount();
});

test("late evidence cannot overwrite a different approval identity", async () => {
  let resolve!: (value: { items: ApprovalInboxItem[]; limit: number; offset: number }) => void;
  vi.spyOn(approvalsApi, "list")
    .mockReturnValueOnce(new Promise((r) => (resolve = r)))
    .mockResolvedValue({
      items: [{ ...value("b"), subject_label: "target B", risk_summary: "risk B" }],
      limit: 200,
      offset: 0,
    });
  const props = {
    runId: "r",
    workspaceId: "w",
    context: { sessionId: "s", allowed: true, decide: vi.fn(), results: {}, ask: null },
    onRevoked: () => {},
  };
  const r = await renderComponent(
    <ApprovalDetail
      {...props}
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        approval_kind: "tool",
        status: "pending",
      }}
    />,
  );
  await act(async () =>
    r.root.render(
      <ApprovalDetail
        {...props}
        approval={{
          approval_id: "b",
          subject_activity_id: "activity-a",
          approval_kind: "tool",
          status: "pending",
        }}
      />,
    ),
  );
  await act(async () => resolve({ items: [value()], limit: 200, offset: 0 }));
  expect(r.container.textContent).toContain("target B");
  expect(r.container.textContent).not.toContain("target A");
  await r.unmount();
});

import { useExecutionApprovalDecision } from "@/hooks/use-execution-approval-decision";
import { sessionApi } from "@/lib/api/session";
vi.mock("@/providers/auth-provider", () => ({
  useAuth: () => ({ user: { id: "u" }, loading: false }),
}));
vi.mock("@/providers/client-data-provider", () => ({
  useClientDataScope: () => ({ scope: { userId: "u", workspaceId: "w" }, scopeRevision: 1 }),
}));
function CommandEvidence() {
  const commands = useExecutionApprovalDecision({
    authority: "ready",
    runId: "r",
    sessionId: "s",
    onChanged: () => {},
  });
  return (
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        approval_kind: "tool",
        status: "pending",
      }}
      runId="r"
      workspaceId="w"
      context={{ sessionId: "s", allowed: true, ...commands, ask: null }}
      onRevoked={() => {}}
    />
  );
}
test("evidence A followed by command-time subject B cannot send a decision", async () => {
  vi.spyOn(approvalsApi, "list")
    .mockResolvedValueOnce({ items: [value()], limit: 200, offset: 0 })
    .mockResolvedValue({
      items: [{ ...value(), subject_activity_id: "activity-b" }],
      limit: 200,
      offset: 0,
    });
  const post = vi
    .spyOn(sessionApi, "decideApproval")
    .mockResolvedValue({ approval_id: "a", run_id: "r", decision: "approved" });
  const r = await renderComponent(<CommandEvidence />);
  expect(r.container.textContent).toContain("target A");
  await act(async () =>
    Array.from(r.container.querySelectorAll("button"))
      .find((b) => b.textContent === "approve")!
      .click(),
  );
  expect(post).not.toHaveBeenCalled();
  expect(r.container.textContent).toContain("decision.unavailable");
  await r.unmount();
});
test("a batched approval renders the batch card with every pending item of its batch", async () => {
  const batched = (approval_id: string, batch_id: string, run_id = "r"): ApprovalInboxItem => ({
    ...value(approval_id),
    run_id,
    subject_activity_id: `activity-${approval_id}`,
    subject_label: `target ${approval_id}`,
    batch_id,
    invocation_id: `invocation-${approval_id}`,
    subject_digest: "d".repeat(64),
  });
  const list = vi.spyOn(approvalsApi, "list").mockResolvedValue({
    items: [
      batched("a", "batch-1"),
      batched("b", "batch-1"),
      batched("c", "batch-2"),
      batched("x", "batch-1", "other-run"),
    ],
    limit: 200,
    offset: 0,
  });
  const decide = vi.fn();
  const r = await renderComponent(
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        approval_kind: "tool",
        status: "pending",
      }}
      runId="r"
      workspaceId="w"
      context={{ sessionId: "s", allowed: true, decide, results: {}, ask: null }}
      onRevoked={() => {}}
    />,
  );
  expect(list).toHaveBeenCalledWith(
    { status: "pending", limit: 200, offset: 0 },
    expect.objectContaining({ workspaceId: "w" }),
  );
  const text = r.container.textContent ?? "";
  expect(text).toContain("approveAll");
  expect(text).toContain("target b");
  expect(text).not.toContain("target c");
  expect(text).not.toContain("target x");
  expect(decide).not.toHaveBeenCalled();
  await r.unmount();
});
test("a read-only run approval shows its risk tier and T2 quorum progress", async () => {
  const r = await renderComponent(
    <ApprovalDetail
      approval={{
        approval_id: "a",
        subject_activity_id: "activity-a",
        status: "pending",
        tier: "T2",
        quorum_progress: { approvals: 1, required: 2 },
      }}
      runId="r"
      workspaceId="w"
      onRevoked={() => {}}
    />,
  );
  expect(r.container.querySelector('[data-testid="risk-tier"]')?.textContent).toBe("riskTier.T2");
  expect(r.container.querySelector('[data-testid="quorum-progress"]')).not.toBeNull();
  expect(r.container.querySelector("button")).toBeNull();
  await r.unmount();
});
