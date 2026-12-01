import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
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
