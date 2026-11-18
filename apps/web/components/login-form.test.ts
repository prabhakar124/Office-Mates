import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api/client";

import { loginErrorMessage } from "./login-form";

describe("loginErrorMessage", () => {
  it("does not reveal whether the email exists", () => {
    expect(loginErrorMessage(new ApiError("x", 401))).toBe("Email or password is incorrect.");
  });

  it("explains an unreachable server", () => {
    expect(loginErrorMessage(new ApiError("x", null))).toMatch(/could not be reached/);
  });

  it("falls back for anything else", () => {
    expect(loginErrorMessage(new Error("boom"))).toMatch(/went wrong/);
    expect(loginErrorMessage(new ApiError("x", 500))).toMatch(/Sign-in failed/);
  });
});
