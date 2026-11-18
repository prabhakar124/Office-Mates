import { describe, expect, it } from "vitest";

import { isPublicPath, loginUrl, safeNextPath } from "./routes";

describe("isPublicPath", () => {
  it("treats only the login page as public", () => {
    expect(isPublicPath("/login")).toBe(true);
    expect(isPublicPath("/")).toBe(false);
    expect(isPublicPath("/loginx")).toBe(false);
    expect(isPublicPath("/knowledge")).toBe(false);
  });
});

describe("safeNextPath", () => {
  it("keeps same-site paths", () => {
    expect(safeNextPath("/knowledge?tab=2")).toBe("/knowledge?tab=2");
  });

  it("refuses anything that could leave the site", () => {
    for (const bad of [null, "", "https://evil.test", "//evil.test", "/\\evil.test", "evil"]) {
      expect(safeNextPath(bad)).toBe("/");
    }
  });

  it("never sends you back to the login page", () => {
    expect(safeNextPath("/login?next=/x")).toBe("/");
  });
});

describe("loginUrl", () => {
  it("remembers where you were going", () => {
    expect(loginUrl("/knowledge?tab=2")).toBe("/login?next=%2Fknowledge%3Ftab%3D2");
    expect(loginUrl("/")).toBe("/login");
  });
});
