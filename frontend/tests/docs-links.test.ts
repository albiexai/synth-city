import { existsSync, readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { describe, expect, it } from "vitest";
import { DOC_PATHS, DOCS_URL, docsUrl } from "../src/lib/constants";

// #1818: every in-app documentation link names a page of the docs site (https://albiex.org/docs/), and that page exists in
// the docs tree of this repository, with the heading that an anchor names.
const DOCS_ROOT = join(__dirname, "..", "..", "docs");
const slug = (heading: string) => heading.toLowerCase().replace(/[^\w\s-]/g, "").trim().replace(/\s+/g, "-");

describe("the in-app documentation links", () => {
  it.each(Object.entries(DOC_PATHS))("%s points to a page that exists on the docs site", (_name, path) => {
    const url = docsUrl(path);
    expect(url.startsWith(`${DOCS_URL}/`)).toBe(true);
    expect(url).not.toContain("github.com");
    const [page, anchor] = path.split("#");
    const file = join(DOCS_ROOT, `${page}.md`);
    expect(existsSync(file), `${page}.md is in the docs tree`).toBe(true);
    if (anchor) {
      const headings = readFileSync(file, "utf8").split("\n").filter(line => /^#{1,6} /.test(line)).map(line => slug(line.replace(/^#+\s+/, "")));
      expect(headings, `${page}.md has a heading for #${anchor}`).toContain(anchor);
    }
  });
});

// #3461: the host monitoring guide names what the pages show. In that page, bold text is only a name from a page.
const GUIDE = "guide/host-monitoring";
const PAGES = [
  "frontend/src/features/host/HostPage.tsx", "frontend/src/features/host/HostSections.tsx",
  "frontend/src/features/host/FreeSpaceChart.tsx",
  "frontend/src/features/host/HostSettingsPage.tsx", "frontend/src/features/host/hostSections.ts",
  "frontend/src/features/host/hostSettings.ts", "frontend/src/features/host/hostReport.ts",
  "frontend/src/components/layout/navTable.ts", "frontend/src/features/factory/components/overview/HostProblemCard.tsx",
  "clients/synth/internal/tui/host.go", "clients/mobile/lib/overview_dashboard.dart",
];
const page = (name: string) => readFileSync(join(DOCS_ROOT, `${name}.md`), "utf8");
const anchors = (name: string) => page(name).split("\n").filter(line => /^#{1,6} /.test(line)).map(line => slug(line.replace(/^#+\s+/, "")));
const links = (name: string) => [...page(name).matchAll(/\]\(([^)\s]+)\)/g)].map(match => match[1]).filter(url => !/^https?:/.test(url));
/** The page of the docs tree that a link of `from` names, and its anchor. */
function target(from: string, link: string) {
  const [path, anchor] = link.split("#");
  const name = !path ? from : join(path.startsWith("/") ? "." : dirname(from), path).replace(/\.md$/, "");
  return { name, anchor };
}

describe("the host monitoring guide", () => {
  it("names only what a page shows", () => {
    const shown = PAGES.map(file => readFileSync(join(DOCS_ROOT, "..", file), "utf8")).join("\n");
    const escape = (name: string) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const names = [...new Set([...page(GUIDE).matchAll(/\*\*([^*]+)\*\*/g)].map(match => match[1]))];
    expect(names.length).toBeGreaterThan(20);
    // A whole label: a string, or the text of an element.
    expect(names.filter(name => !new RegExp(`['"\`>]\\s*${escape(name)}\\s*(['"\`<{:])`).test(shown))).toEqual([]);
  });

  it("has links that work, and the docs link to it", () => {
    const from = [GUIDE, "guide/troubleshooting", "features/dashboard"];
    const all = from.flatMap(source => links(source).map(link => ({ source, ...target(source, link) })));
    const checked = all.filter(link => link.source === GUIDE || link.name === GUIDE);
    expect(new Set(checked.map(link => link.source))).toEqual(new Set(from));
    for (const { source, name, anchor } of checked) {
      expect(existsSync(join(DOCS_ROOT, `${name}.md`)), `${source}: ${name}`).toBe(true);
      if (anchor) expect(anchors(name), `${source}: ${name}#${anchor}`).toContain(anchor);
    }
    expect(readFileSync(join(DOCS_ROOT, ".vitepress", "config.ts"), "utf8")).toContain(`/${GUIDE}`);
  });
});
