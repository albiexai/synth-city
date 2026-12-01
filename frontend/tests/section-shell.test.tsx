import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { Section, type SectionSurface } from "../src/features/factory/components/campaign/SectionShell";

// #1571 part 1 (#1802): every section of the campaign page has its title and summary outside its surface.
afterEach(cleanup);

describe("the section shell", () => {
  it("puts the h3 title and the summary outside every surface and names the section by its title", () => {
    const surfaces: [SectionSurface, string | null][] = [
      ["overview", "bg-card"], ["analysis", "bg-card"], ["detail", "bg-background"], ["bare", null],
    ];
    for (const [surface, cls] of surfaces) {
      cleanup();
      render(<Section id="x" title="Title" summary="3 things" surface={surface}><p>Body text</p></Section>);
      const section = screen.getByRole("region", { name: "Title" });
      const title = within(section).getByRole("heading", { level: 3, name: "Title" });
      const body = screen.getByText("Body text").parentElement!;
      expect(body.contains(title), surface).toBe(false);
      expect(body.contains(screen.getByText("3 things")), surface).toBe(false);
      if (cls) expect(body.className, surface).toContain(cls);
      else expect(body.className, surface).not.toContain("border");
      expect(body.className, surface).toContain("max-w-[60ch]");
    }
  });
});
