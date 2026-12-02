import { describe, expect, it } from "vitest";

import { withDefaults } from "@/components/workflow/schema-form";

describe("withDefaults", () => {
  const schema = {
    properties: {
      alternative: { default: "two-sided" },
      alpha: { default: 0.05 },
      groups: { default: null },
      outcome: { $ref: "#/$defs/VariableRef" },
    },
  };

  it("fills top-level defaults so the form shows what will run", () => {
    expect(withDefaults(schema, { outcome: { column: "y" } })).toEqual({ alternative: "two-sided", alpha: 0.05, outcome: { column: "y" } });
  });

  it("never overrides user or advisor values, and skips null defaults", () => {
    const v = withDefaults(schema, { alpha: 0.01 });
    expect(v.alpha).toBe(0.01);
    expect("groups" in v).toBe(false);
  });
});
