import { useId, useState } from "react";
import { MarkdownRenderer } from "@/components/shared/MarkdownRenderer";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

// #1992: an agent's text (a reply, a lesson, a suggestion or a frozen view) is Markdown. A text longer than about twelve
// lines is capped with Show more. Only its height is clipped: the full text stays in the DOM, so find-in-page and screen
// readers still reach it. The rule reads the source text, so it does not depend on the layout.
const LINES = 12;
const CHARACTERS = 1200;
// eslint-disable-next-line react-refresh/only-export-components
export const isLongText = (text: string) => text.split("\n").length > LINES || text.length > CHARACTERS;

export function CampaignText({ text, className }: { text: string; className?: string }) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const long = isLongText(text);
  return (
    <div className={cn("min-w-0", className)}>
      <div id={id} className={cn("min-w-0 wrap-anywhere", long && !open && "max-h-72 overflow-hidden")}>
        <MarkdownRenderer content={text} className="wrap-anywhere" />
      </div>
      {long && (
        <Button variant="link" size="sm" className="h-auto min-h-11 px-0" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
          {open ? "Show less" : "Show more"}
        </Button>
      )}
    </div>
  );
}
