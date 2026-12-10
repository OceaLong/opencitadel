import { expect, test } from "vitest";

import { parseKindFilter, parseSelection, serializeSelection, withKindFilter } from "./url-state";

test("kind filter round-trips and survives selection serialization", () => {
  expect(parseKindFilter("run=r&kind=model")).toBe("model");
  expect(parseKindFilter("run=r")).toBeNull();
  expect(parseKindFilter("kind=a&kind=b")).toBeNull();
  expect(withKindFilter("run=r&kind=tool", "model")).toBe("run=r&kind=model");
  expect(withKindFilter("run=r&kind=tool", null)).toBe("run=r");
  const { selection } = parseSelection("run=r&kind=model");
  expect(serializeSelection(selection, "run=r&kind=model")).toContain("kind=model");
});
