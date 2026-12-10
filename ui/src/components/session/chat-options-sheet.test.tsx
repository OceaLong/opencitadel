// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from "vitest";

import { mockNextIntl } from "@/test-utils/mocks";
import { renderComponent } from "@/test-utils/render";

vi.mock("next-intl", () =>
  mockNextIntl({
    title: "Chat options",
    loadableSkills: "Loadable skills",
    loadableSkillsHint: "Skills the agent may load when needed.",
    loadableSkillsCount: (values) => `+${String(values?.count)} skills`,
  }),
);

import { LoadableSkillsPicker, skillBindingsFor, toggleLoadableSkill } from "./chat-options-sheet";

const SKILLS = [
  { id: "primary", name: "Primary", icon: "🤖" },
  { id: "notes", name: "Notes" },
  { id: "review", name: "Review" },
];

afterEach(() => {
  document.body.replaceChildren();
  vi.clearAllMocks();
});

describe("chat options: loadable skills (P3-11)", () => {
  it("builds the binding set with at most one primary, first", () => {
    expect(skillBindingsFor("primary", ["notes", "primary", "review"])).toEqual([
      { skill_id: "primary", primary: true },
      { skill_id: "notes", primary: false },
      { skill_id: "review", primary: false },
    ]);
    expect(skillBindingsFor(null, ["notes"])).toEqual([{ skill_id: "notes", primary: false }]);
    expect(skillBindingsFor(undefined, [])).toEqual([]);
  });

  it("toggles a loadable skill keeping binding order", () => {
    expect(toggleLoadableSkill(["notes"], "review")).toEqual(["notes", "review"]);
    expect(toggleLoadableSkill(["notes", "review"], "notes")).toEqual(["review"]);
  });

  it("offers every skill but the primary and shows the loadable count", async () => {
    const { container } = await renderComponent(
      <LoadableSkillsPicker
        skills={SKILLS}
        primaryId="primary"
        value={["notes", "primary"]}
        onChange={vi.fn()}
      />,
    );
    const trigger = container.querySelector("button");
    expect(trigger?.getAttribute("aria-label")).toBe("Loadable skills");
    expect(trigger?.textContent).toContain("+1 skills");
  });

  it("renders nothing when the primary is the only skill", async () => {
    const { container } = await renderComponent(
      <LoadableSkillsPicker
        skills={[SKILLS[0]]}
        primaryId="primary"
        value={[]}
        onChange={vi.fn()}
      />,
    );
    expect(container.querySelector("button")).toBeNull();
  });
});
