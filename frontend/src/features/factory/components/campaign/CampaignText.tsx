import { useEffect, useId, useRef, useState } from "react";
import { MarkdownRenderer } from "@/components/shared/MarkdownRenderer";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

// #1992: an agent's text (a reply, a lesson, a suggestion or a frozen view) is Markdown. A text taller than about twelve
// rendered lines is capped with Show more. The rule reads the rendered height, so a long wrapped paragraph counts too,
// and it is measured again when the width or the visibility changes (a hidden tab has no height until it opens). Only
// the height is clipped: the full text stays in the DOM, so find-in-page and screen readers still reach it.
export function CampaignText({ text, className }: { text: string; className?: string }) {
  const id = useId();
  const content = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [tall, setTall] = useState(false);
  useEffect(() => {
    const element = content.current;
    // While open the text is not clipped, so it cannot be measured against the cap; the toggle stays until it closes.
    if (!element || open || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => setTall(element.scrollHeight > element.clientHeight + 1));
    observer.observe(element);
    return () => observer.disconnect();
  }, [open, text]);
  return (
    <div className={cn("min-w-0", className)}>
      <div ref={content} id={id} className={cn("min-w-0 wrap-anywhere", !open && "max-h-72 overflow-hidden")}>
        <MarkdownRenderer content={text} className="wrap-anywhere" />
      </div>
      {(tall || open) && (
        <Button variant="link" size="sm" className="h-auto min-h-11 px-0" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
          {open ? "Show less" : "Show more"}
        </Button>
      )}
    </div>
  );
}
