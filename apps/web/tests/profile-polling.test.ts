import { describe, expect, it } from "vitest";

import { ApiError } from "@/lib/api/client";
import { PROFILE_POLLS, profileRefetchInterval } from "@/lib/api/hooks";

describe("profile polling after import", () => {
  const notFound = new ApiError(404, "profile_not_found", "No profile", null);
  it("keeps polling while the chained profile job has not produced a profile", () => {
    expect(profileRefetchInterval(notFound, 1)).toBe(2000);
    expect(profileRefetchInterval(notFound, PROFILE_POLLS - 1)).toBe(2000);
  });
  it("stops after the bound, on success and on other errors", () => {
    expect(profileRefetchInterval(notFound, PROFILE_POLLS)).toBe(false);
    expect(profileRefetchInterval(null, 0)).toBe(false);
    expect(profileRefetchInterval(new ApiError(500, "internal_error", "x", null), 0)).toBe(false);
  });
});
