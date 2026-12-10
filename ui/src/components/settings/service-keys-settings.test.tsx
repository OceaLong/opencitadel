// @vitest-environment jsdom

import { act } from "react";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { renderComponent } from "@/test-utils/render";

import en from "../../../messages/en.json";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  revoke: vi.fn(),
  toastError: vi.fn(),
  teams: vi.fn(),
  auth: { user: { id: "u-1", global_role: "user" as string } },
}));

vi.mock("@/lib/api/service-keys", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/service-keys")>()),
  serviceKeysApi: { list: mocks.list, create: mocks.create, revoke: mocks.revoke },
}));
vi.mock("sonner", () => ({ toast: { error: mocks.toastError, success: vi.fn() } }));
vi.mock("@/lib/api/team", () => ({ teamApi: { list: mocks.teams } }));
vi.mock("@/providers/auth-provider", () => ({ useAuth: () => mocks.auth }));

import { ServiceKeysSettings } from "./service-keys-settings";

const t = en.settingsServiceKeys;

const key = (overrides: Record<string, unknown> = {}) => ({
  id: "k-1",
  name: "CI pipeline",
  prefix: "oc_sk_ab",
  created_at: "2026-12-01T00:00:00Z",
  last_used_at: null,
  revoked_at: null,
  scopes: ["runs:read"],
  team_id: null,
  legacy_full: false,
  ...overrides,
});

async function render() {
  const view = await renderComponent(
    <NextIntlClientProvider locale="en" messages={en}>
      <ServiceKeysSettings />
    </NextIntlClientProvider>,
  );
  await act(async () => Promise.resolve());
  return view;
}

const byText = (root: ParentNode, selector: string, text: string) =>
  Array.from(root.querySelectorAll(selector)).find((node) => node.textContent?.trim() === text) as
    | HTMLElement
    | undefined;

function setValue(element: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype =
    element instanceof HTMLTextAreaElement
      ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, "value")?.set?.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

async function openCreate(container: HTMLElement) {
  await act(async () => byText(container, "button", t.createKey)!.click());
  const name = document.body.querySelector("#service-key-name") as HTMLInputElement;
  await act(async () => setValue(name, "Deploy bot"));
}

const scopeBox = (label: string) =>
  document.body.querySelector(`[role="checkbox"][aria-label="${label}"]`) as HTMLButtonElement;

beforeEach(() => {
  mocks.auth.user.global_role = "user";
  mocks.list.mockResolvedValue({
    keys: [key(), key({ id: "k-2", name: "Old key", scopes: [], legacy_full: true })],
  });
  mocks.create.mockResolvedValue({ ...key(), plaintext: "oc_sk_secret" });
  mocks.teams.mockResolvedValue({
    teams: [{ id: "team-1", name: "Finance", description: "", created_at: "2026-12-01" }],
  });
});

afterEach(() => {
  vi.clearAllMocks();
  document.body.replaceChildren();
});

describe("Service key scopes", () => {
  it("service key form requires scopes and lists legacy_full badge", async () => {
    const { container, unmount } = await render();
    const legacy = container.querySelector('[data-legacy-full="true"]');
    expect(legacy?.textContent).toContain(t.legacyFull);
    expect(container.textContent).toContain(t.legacyFullHint);
    expect(container.textContent).toContain("runs:read");

    await openCreate(container);
    await act(async () => byText(document.body, "button", en.common.create)!.click());
    expect(mocks.create).not.toHaveBeenCalled();
    expect(mocks.toastError).toHaveBeenCalledWith(t.scopes.required);

    await act(async () => scopeBox(t.scopes.runsRead).click());
    await act(async () => scopeBox(t.scopes.approvalsDecide).click());
    await act(async () => byText(document.body, "button", en.common.create)!.click());
    expect(mocks.create).toHaveBeenCalledWith({
      name: "Deploy bot",
      scopes: ["runs:read", "approvals:decide"],
    });
    await unmount();
  });

  it("adds kb:read scopes per knowledge base and rejects invalid ids", async () => {
    const { container, unmount } = await render();
    await openCreate(container);
    const kb = document.body.querySelector(
      `textarea[aria-label="${t.scopes.kbIds}"]`,
    ) as HTMLTextAreaElement;
    await act(async () => setValue(kb, "kb_1\nbad id!"));
    expect(kb.getAttribute("aria-invalid")).toBe("true");
    await act(async () => byText(document.body, "button", en.common.create)!.click());
    expect(mocks.create).not.toHaveBeenCalled();

    await act(async () => setValue(kb, "kb_1\nkb-2"));
    await act(async () => byText(document.body, "button", en.common.create)!.click());
    expect(mocks.create).toHaveBeenCalledWith({
      name: "Deploy bot",
      scopes: ["kb:read:kb_1", "kb:read:kb-2"],
    });
    await unmount();
  });

  it("auditors can only pick read scopes", async () => {
    mocks.auth.user.global_role = "auditor";
    const { container, unmount } = await render();
    await openCreate(container);
    expect(scopeBox(t.scopes.a2aInvoke).disabled).toBe(true);
    expect(scopeBox(t.scopes.approvalsDecide).disabled).toBe(true);
    expect(scopeBox(t.scopes.runsRead).disabled).toBe(false);
    expect(document.body.textContent).toContain(t.scopes.auditorReadOnly);
    await unmount();
  });

  it("binds a new key to a team and shows the binding in the list", async () => {
    mocks.list.mockResolvedValue({ keys: [key({ team_id: "team-1" })] });
    const { container, unmount } = await render();
    expect(container.querySelector('[data-team-binding="team-1"]')?.textContent).toContain(
      "Finance",
    );
    await openCreate(container);
    const team = document.body.querySelector(
      `select[aria-label="${t.team.label}"]`,
    ) as HTMLSelectElement;
    expect(Array.from(team.options).map((option) => option.value)).toEqual(["", "team-1"]);
    await act(async () => {
      team.value = "team-1";
      team.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => scopeBox(t.scopes.runsRead).click());
    await act(async () => byText(document.body, "button", en.common.create)!.click());
    expect(mocks.create).toHaveBeenCalledWith({
      name: "Deploy bot",
      scopes: ["runs:read"],
      team_id: "team-1",
    });
    await unmount();
  });
});
