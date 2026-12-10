// @vitest-environment jsdom
import { act } from "react";
import { expect, test, vi } from "vitest";

import { renderComponent } from "@/test-utils/render";

const api = vi.hoisted(() => ({
  list: vi.fn(),
  datasets: vi.fn(),
  datasetVersions: vi.fn(),
  recordings: vi.fn(),
  environments: vi.fn(),
}));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("@/lib/api/evaluations", () => ({ evaluationApi: api }));
import { emptySuite, SuiteEditor } from "./suite-editor";

const access = { workspaceId: "workspace", canManage: true, canRun: true, canRegister: false };

test("replay_full is selectable, keeps recording picker and clears environment", async () => {
  api.list.mockResolvedValue({ items: [], next_cursor: null });
  api.datasets.mockResolvedValue([]);
  api.recordings.mockResolvedValue({ items: [], next_cursor: null });
  api.environments.mockResolvedValue({ items: [], next_cursor: null });
  const onChange = vi.fn();
  const view = await renderComponent(
    <SuiteEditor
      value={{ ...emptySuite(), mode: "replay_full" }}
      onChange={onChange}
      access={access}
    />,
  );
  const options = Array.from(view.container.querySelectorAll("option")).map((o) => o.value);
  expect(options).toContain("replay_full");
  expect(view.container.textContent).toContain("recordingSafety");
  const select = Array.from(view.container.querySelectorAll("select")).find((s) =>
    Array.from(s.options).some((o) => o.value === "replay_full"),
  )!;
  await act(async () => {
    select.value = "isolated";
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  expect(onChange).toHaveBeenCalledWith(
    expect.objectContaining({
      mode: "isolated",
      environment_version: null,
      recording_versions: [],
    }),
  );
  await view.unmount();
});
