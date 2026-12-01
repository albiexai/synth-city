import type { ReactNode } from "react";

// #1571 part 1 (#1802): one frame for every section of the campaign page. The title and a one-line summary sit outside
// the surface, so you can see where a section starts and ends. Every section title is an h3; its sub-headings are h4.
// A surface is never put inside another surface: inner groups are rows with a divider.
const SURFACE = {
  overview: "rounded-lg border bg-card p-4",
  analysis: "rounded-lg border bg-card p-4",
  detail: "rounded-lg border border-border/60 bg-background p-4",
  bare: "",
} as const;
export type SectionSurface = keyof typeof SURFACE;

/** A row inside a surface: a divider above it, no box. The first row has no divider. */
export const ROW = "min-w-0 border-t pt-3 first:border-t-0 first:pt-0";

export function Section({ id, title, summary, surface = "analysis", hideTitle = false, children }: {
  id: string;
  title: string;
  summary?: ReactNode;
  surface?: SectionSurface;
  /** The title is for assistive technology only: the tab already says what the section is (#1839). */
  hideTitle?: boolean;
  children: ReactNode;
}) {
  return (
    <section aria-labelledby={id} className="min-w-0 space-y-4">
      <div className={hideTitle ? "contents" : "flex flex-wrap items-baseline justify-between gap-x-4 gap-y-1"}>
        <h3 id={id} className={hideTitle ? "sr-only" : "text-lg font-semibold wrap-anywhere"}>{title}</h3>
        {summary && <p className={hideTitle ? "sr-only" : "text-sm text-muted-foreground wrap-anywhere"}>{summary}</p>}
      </div>
      <div className={`min-w-0 space-y-3 [&_p]:max-w-[60ch] ${SURFACE[surface]}`}>{children}</div>
    </section>
  );
}
