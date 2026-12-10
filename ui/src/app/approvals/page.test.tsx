// @vitest-environment jsdom

import { act } from "react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ApprovalInboxItem } from "@/lib/api/approvals";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  decideApproval: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));

vi.mock("@/lib/api/approvals", () => ({ approvalsApi: { list: mocks.list } }));
vi.mock("sonner", () => ({ toast: { success: mocks.toastSuccess, error: mocks.toastError } }));
vi.mock("@/lib/api/session", () => ({ sessionApi: { decideApproval: mocks.decideApproval } }));

import ApprovalsPage from "./page";

const item = (overrides: Partial<ApprovalInboxItem> = {}): ApprovalInboxItem => ({
  approval_id: "a-1",
  run_id: "run-1",
  source_entity_type: "session",
  source_entity_id: "s-1",
  approval_kind: "tool_effect",
  subject_activity_id: "act-1",
  subject_label: "transfer_funds",
  risk_summary: "Moves money",
  status: "pending",
  decision: null,
  decided_by_user_id: null,
  requested_at: "2026-12-03T01:00:00Z",
  decided_at: null,
  tier: "T2",
  matched_policy_ids: ["tier-t2-irreversible", "team-finance"],
  preview_status: "ready",
  preview_changed: false,
  preview_summary: "Transfer 100 EUR to account 42",
  credential_scopes: [{ integration_name: "bank-api", scope: "payments:write" }],
  quorum_progress: { approvals: 1, required: 2 },
  ...overrides,
});

async function renderPage(items: ApprovalInboxItem[]) {
  mocks.list.mockResolvedValue({ items });
  const view = await renderComponent(
    <NextIntlClientProvider locale="en" messages={en}>
      <ApprovalsPage />
    </NextIntlClientProvider>,
  );
  await act(async () => Promise.resolve());
  return view;
}

const button = (root: ParentNode, label: string) =>
  Array.from(root.querySelectorAll("button")).find((node) => node.textContent?.trim() === label) as
    | HTMLButtonElement
    | undefined;

async function typeInto(element: HTMLTextAreaElement, value: string) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set?.call(
      element,
      value,
    );
    element.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

beforeEach(() => {
  mocks.decideApproval.mockResolvedValue({ run_id: "run-1", approval_id: "a-1", decision: "x" });
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.replaceChildren();
});

describe("Approval inbox governance card", () => {
  it("shows T2 badge, quorum 1/2 and policy hits on approval card", async () => {
    const { container, unmount } = await renderPage([item()]);
    const text = container.textContent ?? "";
    expect(text).toContain(en.approvals.riskTier.T2);
    expect(text).toContain("Quorum 1/2");
    expect(text).toContain("tier-t2-irreversible");
    expect(text).toContain("team-finance");
    expect(text).toContain("bank-api");
    expect(text).toContain("payments:write");
    expect(text).toContain("Transfer 100 EUR to account 42");
    await unmount();
  });

  it("renders untrusted preview text as plain text without links or markup", async () => {
    const hostile =
      '[click here](https://evil.example) <img src=x onerror="alert(1)"> https://evil.example/x';
    const { container, unmount } = await renderPage([item({ preview_summary: hostile })]);
    expect(container.textContent).toContain(hostile);
    expect(container.querySelector("img")).toBeNull();
    const links = Array.from(container.querySelectorAll("a")).map((a) => a.getAttribute("href"));
    expect(links.some((href) => href?.includes("evil.example"))).toBe(false);
    await unmount();
  });

  it("marks preview_unavailable and hides quorum for single-approver tiers", async () => {
    const { container, unmount } = await renderPage([
      item({
        tier: "T1",
        preview_status: "preview_unavailable",
        preview_summary: null,
        quorum_progress: null,
      }),
    ]);
    const text = container.textContent ?? "";
    expect(text).toContain(en.approvals.previewUnavailable);
    expect(text).toContain(en.approvals.riskTier.T1);
    expect(text).not.toContain("Quorum");
    await unmount();
  });

  it("labels a re-approval whose preview changed since the previous approval", async () => {
    const { container, unmount } = await renderPage([
      item({ preview_changed: true, preview_summary: "--- a\n+++ b\n+new line" }),
    ]);
    const label = container.querySelector('[data-testid="preview-changed"]');
    expect(label?.textContent).toBe(en.approvals.previewChanged);
    expect(container.textContent).toContain("+new line");
    await unmount();
    const plain = await renderPage([item()]);
    expect(plain.container.querySelector('[data-testid="preview-changed"]')).toBeNull();
    await plain.unmount();
  });

  it("default primary action is decline_with_feedback", async () => {
    const { container, unmount } = await renderPage([item()]);
    const decline = button(container, en.approvals.declineWithFeedback);
    expect(decline).toBeTruthy();
    // 「拒绝并取消 Run」不在首屏，只在附意见面板里作为次级动作出现。
    expect(button(container, en.approvals.rejectAndCancel)).toBeUndefined();
    await act(async () => decline!.click());
    const feedback = container.querySelector(
      `textarea[aria-label="${en.approvals.feedbackLabel}"]`,
    ) as HTMLTextAreaElement;
    expect(feedback).toBeTruthy();
    expect(document.activeElement).toBe(feedback);
    await typeInto(feedback, "Use the sandbox account instead");
    const submit = container.querySelector("form button[type=submit]") as HTMLButtonElement;
    expect(submit.textContent).toContain(en.approvals.declineSubmit);
    await act(async () => submit.click());
    expect(mocks.decideApproval).toHaveBeenCalledWith(
      "a-1",
      "declined_with_feedback",
      "Use the sandbox account instead",
    );
    await unmount();
  });

  it("reject (cancel run) is a secondary action in the feedback panel", async () => {
    const { container, unmount } = await renderPage([item()]);
    await act(async () => button(container, en.approvals.declineWithFeedback)!.click());
    const feedback = container.querySelector("textarea") as HTMLTextAreaElement;
    await typeInto(feedback, "Not allowed");
    const reject = button(container, en.approvals.rejectAndCancel);
    expect(reject?.getAttribute("type")).toBe("button");
    await act(async () => reject!.click());
    expect(mocks.decideApproval).toHaveBeenCalledWith("a-1", "rejected", "Not allowed");
    await unmount();
  });

  it("requires feedback before declining", async () => {
    const { container, unmount } = await renderPage([item()]);
    await act(async () => button(container, en.approvals.declineWithFeedback)!.click());
    const submit = container.querySelector("form button[type=submit]") as HTMLButtonElement;
    await act(async () => submit.click());
    expect(mocks.decideApproval).not.toHaveBeenCalled();
    await unmount();
  });

  it("a T2 approve vote says the vote was recorded, not approved", async () => {
    const { container, unmount } = await renderPage([
      item({ quorum_progress: { approvals: 0, required: 2 } }),
    ]);
    await act(async () => button(container, en.approvalActions.approve)!.click());
    expect(mocks.decideApproval).toHaveBeenCalledWith("a-1", "approved", "");
    expect(mocks.toastSuccess).toHaveBeenCalledWith(en.approvals.voteRecorded);
    // 决定后重新拉取收件箱，以服务端的进度为准。
    expect(mocks.list).toHaveBeenCalledTimes(2);
    await unmount();
  });

  it("a single-approver approve reports approved", async () => {
    const { container, unmount } = await renderPage([item({ tier: "T1", quorum_progress: null })]);
    await act(async () => button(container, en.approvalActions.approve)!.click());
    expect(mocks.toastSuccess).toHaveBeenCalledWith(en.approvals.approveSuccess);
    await unmount();
  });

  it("shows the backend refusal of a second vote by the same approver on the card", async () => {
    mocks.decideApproval.mockRejectedValueOnce(new Error("You already approved this call"));
    const { container, unmount } = await renderPage([item()]);
    await act(async () => button(container, en.approvalActions.approve)!.click());
    expect(container.querySelector('[role="alert"]')?.textContent).toBe(
      "You already approved this call",
    );
    await unmount();
  });
});
