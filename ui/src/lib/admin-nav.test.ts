import { describe, expect, it } from "vitest";

import { matchAdminNav } from "./admin-nav";

describe("admin nav observability entry", () => {
  it("is registered as an admin-only entry that matches its page", () => {
    const item = matchAdminNav("/admin/observability");
    expect(item?.labelKey).toBe("observability");
    expect(item?.adminOnly).toBe(true);
  });
});
