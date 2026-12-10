// @vitest-environment jsdom
import { expect, test, vi } from "vitest";

import { renderComponent } from "@/test-utils/render";
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));
vi.mock("./version-picker", () => ({ VersionPicker: () => null }));
import { emptyRubric, RubricFields } from "./rubric-fields";
const access = { workspaceId: "workspace", canManage: true, canRun: true, canRegister: false };

test("default rubric carries the two trajectory dimensions", () => {
  const rubric = emptyRubric(((key: string) => key) as never);
  expect((rubric.dimensions ?? []).map((d) => [d.id, d.evidence])).toEqual([
    ["correctness", "output"],
    ["completeness", "output"],
    ["source_support", "output"],
    ["process_efficiency", "trajectory"],
    ["tool_appropriateness", "trajectory"],
  ]);
});

test("evidence selector changes only that dimension", async () => {
  const rubric = emptyRubric(((key: string) => key) as never);
  const onChange = vi.fn();
  const view = await renderComponent(
    <RubricFields value={rubric} onChange={onChange} access={access} />,
  );
  const selects = Array.from(view.container.querySelectorAll("select")).filter((s) =>
    Array.from(s.options).some((o) => o.value === "trajectory"),
  );
  expect(selects).toHaveLength(5);
  expect(selects[3].value).toBe("trajectory");
  expect(selects[0].value).toBe("output");
});

test("judge mode selector reads stored rubrics as pointwise and switches to pairwise", async () => {
  const stored: Partial<ReturnType<typeof emptyRubric>> = emptyRubric(
    ((key: string) => key) as never,
  );
  delete stored.judge_mode;
  const onChange = vi.fn();
  const view = await renderComponent(
    <RubricFields value={stored as never} onChange={onChange} access={access} />,
  );
  const select = Array.from(view.container.querySelectorAll("select")).find((s) =>
    Array.from(s.options).some((o) => o.value === "pairwise"),
  )!;
  expect(select.value).toBe("pointwise");
  select.value = "pairwise";
  select.dispatchEvent(new Event("change", { bubbles: true }));
  expect(onChange).toHaveBeenLastCalledWith(expect.objectContaining({ judge_mode: "pairwise" }));
  await view.unmount();
});
