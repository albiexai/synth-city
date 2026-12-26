import { type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import type { CampaignChainResponse, ChainState, ChainStation } from "@/types/factory";
import { anchor } from "../styles";
import { chainStates } from "./chainStates";

// The most urgent state first.
const order = (Object.keys(chainStates) as ChainState[]).reverse();

const link = (href: string, text: string) => (
  <a className={cn(anchor, "break-all")} href={href} target="_blank" rel="noreferrer">{text}</a>
);

function Row({ name, children }: { name: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-xs text-muted-foreground">{name}</dt>
      <dd>{children}</dd>
    </div>
  );
}

const list = (items: ReactNode[]) =>
  items.length ? items.flatMap((item, index) => (index ? [", ", item] : [item])) : "Nothing";

/** What the graph says about the selected issue. */
export function ChainDetails({ data, station, onClose }: {
  data: CampaignChainResponse; station: ChainStation; onClose: () => void;
}) {
  const number = station.issue_number;
  const issues = new Map([...data.stations, ...data.unplaced].map((issue) => [issue.issue_number, issue]));
  const issue = (each: number) => <span key={each}>{link(issues.get(each)?.url ?? station.url, `#${each}`)}</span>;
  const repository = data.repositories.find((each) => each.scope_id === data.scope_id)?.repository;
  const outside = data.outside.filter((each) => each.holds.includes(number)).map((each) => (
    <span key={each.id}>
      {each.hidden
        ? "an issue that you cannot see"
        : link(each.url!, `${each.repository === repository ? "" : each.repository}#${each.issue_number}`)}
    </span>
  ));
  return (
    // Beside the graph on a wide screen; a sheet at the bottom on a narrow one.
    <aside aria-label="Selected issue" className={cn("space-y-3 rounded-lg border bg-card p-3 text-sm lg:w-72 lg:shrink-0",
      "max-lg:fixed max-lg:inset-x-0 max-lg:bottom-0 max-lg:z-20 max-lg:max-h-[46vh] max-lg:overflow-y-auto",
      "max-lg:rounded-b-none max-lg:shadow-[0_-8px_24px_rgb(0_0_0/0.3)]")}>
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <b>#{number}</b>
          <div className="break-words">{station.title}</div>
        </div>
        <Button type="button" variant="outline" size="sm" onClick={onClose}>Close</Button>
      </div>
      <dl className="space-y-2">
        <Row name="States">
          {order.filter((state) => station.states.includes(state)).map((state) => {
            const { label, icon: Icon, text } = chainStates[state];
            return (
              <span key={state} className={cn("flex items-center gap-1.5", text)}>
                <Icon aria-hidden="true" className="h-3.5 w-3.5" />{label}
              </span>
            );
          })}
        </Row>
        {station.delivery_note && <Row name="Delivery note">Closed without a delivery</Row>}
        <Row name="Waits for">
          {list([...data.links.filter((each) => each.to === number).map((each) => issue(each.from)), ...outside])}
        </Row>
        <Row name="Holds">{list(data.links.filter((each) => each.from === number).map((each) => issue(each.to)))}</Row>
        <Row name="Owner">{station.owner ?? "None yet"}</Row>
        {station.pull && (
          <Row name="Pull request">
            {link(station.pull.url, `#${station.pull.number} · ${station.pull.state === "open" ? "Open" : "Merged"}`)}
          </Row>
        )}
      </dl>
      {link(station.url, "Open the issue on GitHub")}
    </aside>
  );
}
