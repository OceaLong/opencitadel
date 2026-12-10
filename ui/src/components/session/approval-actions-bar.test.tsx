// @vitest-environment jsdom

import { act } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { ApprovalEventData } from "@/lib/api/types";

import { mockNextIntl, mockSonner } from "@/test-utils/mocks";
import { renderComponent } from "@/test-utils/render";

vi.mock("next-intl", () =>
  mockNextIntl({
    toolConfirmTitle: "Tool action requires approval",
    approve: "Approve",
    reject: "Reject",
    unknownTool: "Unknown tool",
    cancel: "Cancel",
  }),
);
vi.mock("sonner", () => mockSonner());

import { ApprovalActionsBar } from "./approval-actions-bar";

function makeApproval(overrides: Partial<ApprovalEventData> = {}): ApprovalEventData {
  return {
    approval_id: "appr-1",
    kind: "tool",
    payload: { tool_name: "run_shell", note: "This command mutates the workspace" },
    options: ["approve", "reject"],
    schema_version: 1,
    visibility: "user",
    channel: "ui",
    persist: true,
    created_at: 1725400000,
    ...overrides,
  };
}

function buttonsOf(container: HTMLElement): HTMLButtonElement[] {
  return [...container.querySelectorAll("button")];
}

afterEach(() => {
  document.body.replaceChildren();
  vi.clearAllMocks();
});

describe("ApprovalActionsBar", () => {
  it("renders the tool approval prompt with approve and reject buttons", async () => {
    const { container, unmount } = await renderComponent(
      <ApprovalActionsBar approval={makeApproval()} onSend={vi.fn()} />,
    );

    expect(container.textContent).toContain("Tool action requires approval");
    expect(container.textContent).toContain("run_shell");
    expect(container.textContent).toContain("This command mutates the workspace");
    const labels = buttonsOf(container).map((button) => button.textContent);
    expect(labels).toEqual(["Approve", "Reject"]);
    await unmount();
  });

  it("clicking approve sends the approve decision", async () => {
    const onSend = vi.fn();
    const { container, unmount } = await renderComponent(
      <ApprovalActionsBar approval={makeApproval()} onSend={onSend} />,
    );

    await act(async () => {
      buttonsOf(container)
        .find((button) => button.textContent === "Approve")!
        .click();
    });

    expect(onSend).toHaveBeenCalledTimes(1);
    expect(onSend).toHaveBeenCalledWith("approve", undefined);
    await unmount();
  });

  it("disables the decision buttons when disabled", async () => {
    const { container, unmount } = await renderComponent(
      <ApprovalActionsBar approval={makeApproval()} onSend={vi.fn()} disabled />,
    );

    expect(buttonsOf(container).every((button) => button.disabled)).toBe(true);
    await unmount();
  });
});

it("an open reject form is destroyed when authority is lost", async () => {
  const onSend = vi.fn(),
    approval = makeApproval();
  const r = await renderComponent(<ApprovalActionsBar approval={approval} onSend={onSend} />);
  await act(async () =>
    buttonsOf(r.container)
      .find((b) => b.textContent === "Reject")!
      .click(),
  );
  expect(r.container.querySelector("textarea")).not.toBeNull();
  await act(async () =>
    r.root.render(<ApprovalActionsBar approval={approval} onSend={onSend} disabled />),
  );
  expect(r.container.querySelector("textarea")).toBeNull();
  expect(buttonsOf(r.container).every((b) => b.disabled)).toBe(true);
  expect(onSend).not.toHaveBeenCalled();
  await r.unmount();
});

it("with onDecline, decline with feedback is the primary negative action and reject is secondary", async () => {
  const onSend = vi.fn(),
    onDecline = vi.fn();
  const r = await renderComponent(
    <ApprovalActionsBar approval={makeApproval()} onSend={onSend} onDecline={onDecline} />,
  );
  expect(buttonsOf(r.container).map((b) => b.textContent)).toEqual([
    "Approve",
    "declineWithFeedback",
  ]);
  await act(async () =>
    buttonsOf(r.container)
      .find((b) => b.textContent === "declineWithFeedback")!
      .click(),
  );
  const textarea = r.container.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set?.call(
      textarea,
      "Use staging",
    );
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  const submit = r.container.querySelector("form button[type=submit]") as HTMLButtonElement;
  expect(submit.textContent).toBe("declineSubmit");
  await act(async () => submit.click());
  expect(onDecline).toHaveBeenCalledWith("Use staging");
  expect(onSend).not.toHaveBeenCalled();
  await r.unmount();
});

it("with onDecline, reject and cancel run still sends a reject", async () => {
  const onSend = vi.fn(),
    onDecline = vi.fn();
  const r = await renderComponent(
    <ApprovalActionsBar approval={makeApproval()} onSend={onSend} onDecline={onDecline} />,
  );
  await act(async () =>
    buttonsOf(r.container)
      .find((b) => b.textContent === "declineWithFeedback")!
      .click(),
  );
  const textarea = r.container.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set?.call(
      textarea,
      "Too risky",
    );
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () =>
    buttonsOf(r.container)
      .find((b) => b.textContent === "rejectAndCancel")!
      .click(),
  );
  expect(onSend.mock.calls[0][0]).toBe("reject: Too risky");
  expect(onDecline).not.toHaveBeenCalled();
  await r.unmount();
});

it("keeps the feedback form and text when declining fails", async () => {
  const onDecline = vi.fn().mockRejectedValue(new Error("refused"));
  const r = await renderComponent(
    <ApprovalActionsBar approval={makeApproval()} onSend={vi.fn()} onDecline={onDecline} />,
  );
  await act(async () =>
    buttonsOf(r.container)
      .find((b) => b.textContent === "declineWithFeedback")!
      .click(),
  );
  const textarea = r.container.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value")?.set?.call(
      textarea,
      "Use staging",
    );
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () =>
    (r.container.querySelector("form button[type=submit]") as HTMLButtonElement).click(),
  );
  expect(onDecline).toHaveBeenCalledOnce();
  expect(r.container.querySelector("textarea")?.value).toBe("Use staging");
  await r.unmount();
});
