// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";

import { type ApprovalInboxItem, approvalsApi } from "@/lib/api/approvals";
import * as fetchModule from "@/lib/api/fetch";

import { renderComponent } from "@/test-utils/render";

import { ApprovalLineage } from "./approval-lineage";

vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));

const item = (overrides: Partial<ApprovalInboxItem> = {}): ApprovalInboxItem =>
  ({
    approval_id: "a-1",
    run_id: "child",
    source_entity_type: "delegation",
    source_entity_id: "d-1",
    approval_kind: "tool_effect",
    subject_activity_id: "act-1",
    subject_label: "export_record",
    risk_summary: "Export",
    status: "pending",
    decision: null,
    decided_by_user_id: null,
    requested_at: "2026-12-03T01:00:00Z",
    decided_at: null,
    lineage: { root_run_id: "root", parent_run_id: "parent", delegation_id: "d-1" },
    brief: { summary: "Export record 3." },
    ...overrides,
  }) as ApprovalInboxItem;

afterEach(() => {
  vi.restoreAllMocks();
  document.body.replaceChildren();
});

test("a delegated child's approval links its parent run and shows the brief", async () => {
  const view = await renderComponent(<ApprovalLineage item={item()} />);
  const link = view.container.querySelector("a");
  expect(link?.getAttribute("href")).toBe("/runs/parent");
  expect(view.container.textContent).toContain("delegatedFrom");
  expect(view.container.textContent).toContain("Export record 3.");
  await view.unmount();
});

test("a root run's approval shows no lineage", async () => {
  const view = await renderComponent(
    <ApprovalLineage
      item={item({
        lineage: { root_run_id: "child", parent_run_id: null, delegation_id: null },
        brief: null,
      })}
    />,
  );
  expect(view.container.textContent).toBe("");
  await view.unmount();
});

test("the inbox requests approvals grouped by root run", async () => {
  const get = vi
    .spyOn(fetchModule, "get")
    .mockResolvedValue({ items: [], limit: 10, offset: 0 } as never);
  await approvalsApi.list({ status: "pending", limit: 10, offset: 0, groupBy: "root_run" });
  expect(get.mock.calls[0][0]).toBe(
    "/approvals?status=pending&limit=10&offset=0&group_by=root_run",
  );
});
