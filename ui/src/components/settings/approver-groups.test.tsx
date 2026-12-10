// @vitest-environment jsdom

import { act } from "react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { ApproverGroup } from "@/lib/api/approver-groups";
import type { TeamMemberDetail } from "@/lib/api/team";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";
import zh from "../../../messages/zh.json";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  rename: vi.fn(),
  remove: vi.fn(),
  addMember: vi.fn(),
  removeMember: vi.fn(),
}));

vi.mock("@/lib/api/approver-groups", () => ({ approverGroupsApi: mocks }));

import { ApproverGroups } from "./approver-groups";

const t = en.approverGroups;

const MEMBERS: TeamMemberDetail[] = [
  {
    user_id: "u-1",
    role: "owner",
    joined_at: "2026-12-01T00:00:00Z",
    display_name: "Alice",
    email: "alice@example.com",
    avatar_url: "",
  },
  {
    user_id: "u-2",
    role: "member",
    joined_at: "2026-12-01T00:00:00Z",
    display_name: "Bob",
    email: "bob@example.com",
    avatar_url: "",
  },
];

const group = (overrides: Partial<ApproverGroup> = {}): ApproverGroup => ({
  id: "g-1",
  team_id: "team-1",
  name: "Finance approvers",
  created_by: "u-1",
  created_at: "2026-12-01T00:00:00Z",
  members: [{ user_id: "u-1", added_by: "u-1", added_at: "2026-12-01T00:00:00Z" }],
  ...overrides,
});

async function render() {
  const view = await renderComponent(
    <NextIntlClientProvider locale="en" messages={en}>
      <ApproverGroups teamId="team-1" members={MEMBERS} />
    </NextIntlClientProvider>,
  );
  await act(async () => Promise.resolve());
  return view;
}

function setValue(element: HTMLInputElement | HTMLSelectElement, value: string) {
  if (element instanceof HTMLSelectElement) {
    element.value = value;
    element.dispatchEvent(new Event("change", { bubbles: true }));
    return;
  }
  Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value")?.set?.call(
    element,
    value,
  );
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

const button = (root: ParentNode, label: string) =>
  Array.from(root.querySelectorAll("button")).find(
    (node) => node.textContent?.trim() === label || node.getAttribute("aria-label") === label,
  ) as HTMLButtonElement | undefined;

beforeEach(() => {
  mocks.list.mockResolvedValue({ items: [group()] });
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.replaceChildren();
});

describe("Approver groups", () => {
  it("lists groups with member names", async () => {
    const { container, unmount } = await render();
    expect(mocks.list).toHaveBeenCalledWith("team-1");
    expect(container.textContent).toContain("Finance approvers");
    expect(container.textContent).toContain("Alice");
    await unmount();
  });

  it("creates a group from a labelled form", async () => {
    mocks.create.mockResolvedValue(group({ id: "g-2", name: "Ops", members: [] }));
    const { container, unmount } = await render();
    const name = container.querySelector(`input[aria-label="${t.nameLabel}"]`) as HTMLInputElement;
    await act(async () => setValue(name, "  Ops  "));
    await act(async () => button(container, t.create)!.click());
    expect(mocks.create).toHaveBeenCalledWith("team-1", "Ops");
    expect(container.textContent).toContain("Ops");
    await unmount();
  });

  it("adds and removes team members", async () => {
    mocks.addMember.mockResolvedValue(
      group({
        members: [
          { user_id: "u-1", added_by: "u-1", added_at: "2026-12-01T00:00:00Z" },
          { user_id: "u-2", added_by: "u-1", added_at: "2026-12-02T00:00:00Z" },
        ],
      }),
    );
    mocks.removeMember.mockResolvedValue(group({ members: [] }));
    const { container, unmount } = await render();
    const picker = container.querySelector(
      `select[aria-label="${t.addMemberLabel}"]`,
    ) as HTMLSelectElement;
    // 已在组内的成员不出现在候选里。
    expect(Array.from(picker.options).map((option) => option.value)).toEqual(["", "u-2"]);
    await act(async () => setValue(picker, "u-2"));
    await act(async () => button(container, t.addMember)!.click());
    expect(mocks.addMember).toHaveBeenCalledWith("team-1", "g-1", "u-2");
    expect(container.textContent).toContain("Bob");

    const remove = button(container, t.removeMember.replace("{name}", "Alice"))!;
    await act(async () => remove.click());
    expect(mocks.removeMember).toHaveBeenCalledWith("team-1", "g-1", "u-1");
    expect(container.textContent).toContain(t.noMembers);
    await unmount();
  });

  it("renames and deletes a group after confirmation", async () => {
    mocks.rename.mockResolvedValue(group({ name: "Treasury" }));
    mocks.remove.mockResolvedValue(undefined);
    const { container, unmount } = await render();
    await act(async () =>
      button(container, t.renameGroup.replace("{name}", "Finance approvers"))!.click(),
    );
    const input = container.querySelector(
      `input[aria-label="${t.renameLabel}"]`,
    ) as HTMLInputElement;
    await act(async () => setValue(input, "Treasury"));
    await act(async () => button(container, t.save)!.click());
    expect(mocks.rename).toHaveBeenCalledWith("team-1", "g-1", "Treasury");
    expect(container.textContent).toContain("Treasury");

    await act(async () => button(container, t.deleteGroup.replace("{name}", "Treasury"))!.click());
    expect(mocks.remove).not.toHaveBeenCalled();
    await act(async () => button(document.body, en.common.delete)!.click());
    expect(mocks.remove).toHaveBeenCalledWith("team-1", "g-1");
    expect(container.textContent).toContain(t.empty);
    await unmount();
  });

  it("shows a load error with retry instead of the empty state", async () => {
    mocks.list.mockRejectedValueOnce(new Error("forbidden"));
    const { container, unmount } = await render();
    expect(container.textContent).toContain(t.loadFailed);
    expect(container.textContent).not.toContain(t.empty);
    const name = container.querySelector(`input[aria-label="${t.nameLabel}"]`) as HTMLInputElement;
    expect(name.disabled).toBe(true);
    expect(button(container, t.create)!.disabled).toBe(true);
    await act(async () => button(container, t.retry)!.click());
    expect(name.disabled).toBe(false);
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("Finance approvers");
    await unmount();
  });

  it("zh and en message files have identical key sets", () => {
    const keys = (value: unknown, prefix = ""): string[] =>
      typeof value === "object" && value !== null
        ? Object.entries(value).flatMap(([key, child]) => keys(child, `${prefix}${key}.`))
        : [prefix.slice(0, -1)];
    expect(keys(zh).sort()).toEqual(keys(en).sort());
  });
});
