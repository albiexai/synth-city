import { useEffect } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import type { CampaignPageResponse } from "@/types/factory";
import { CampaignCIDetail } from "../components/campaign/CampaignCI";
import { reasonText } from "../components/campaign/campaignReasons";
import { ReadStatus } from "../components/ReadStatus";
import { anchor } from "../components/styles";
import { useObservation } from "../reads";

// #1571 part 4: the per-check CI detail of a campaign, on its own page. It reads the same snapshot as the campaign page,
// so it adds no backend read and shows the same figures. ``?check=`` marks the required check that a bottleneck card names,
// and ``?repository=`` keeps the repository view of the page that linked here.
const positiveId = /^[1-9]\d{0,18}$/;

export function CampaignCIPage() {
  const { campaignId = "" } = useParams();
  const [params] = useSearchParams();
  const valid = positiveId.test(campaignId);
  const repository = params.get("repository");
  const linked = params.get("check");
  const state = useObservation<CampaignPageResponse>(
    valid ? `factory/campaigns/${campaignId}/snapshot${repository ? `?repository=${encodeURIComponent(repository)}` : ""}` : null,
  );
  const data = state.data;
  const back = `/insights/retrospectives/${campaignId}${repository ? `?repository=${encodeURIComponent(repository)}` : ""}`;
  // The marked check comes into view once the page has its figures.
  const ready = Boolean(data?.snapshot?.ci);
  useEffect(() => {
    if (ready && linked) document.querySelector('[aria-current="true"]')?.scrollIntoView?.({ block: "center" });
  }, [ready, linked]);
  return (
    <section className="space-y-4">
      <nav aria-label="Breadcrumb" className="min-w-0 text-sm text-muted-foreground wrap-anywhere">
        <Link className={anchor} to="/insights/retrospectives">Retrospectives</Link> ›{" "}
        <Link className={anchor} to={back}>{data?.campaign.selector ?? "Campaign"}</Link> › CI checks
      </nav>
      <h3 className="text-xl font-semibold wrap-anywhere">CI checks{data ? ` · ${data.campaign.selector}` : ""}</h3>
      {!valid ? (
        <p role="alert" className="rounded border p-3 text-sm">This campaign does not exist.</p>
      ) : (
        <>
          <ReadStatus state={state} missing="campaign" back={{ to: "/insights/retrospectives", label: "Back to Retrospectives" }} />
          {data && (data.source === "building" ? (
            <p role="status" className="rounded border p-3 text-sm">Building the campaign snapshot…</p>
          ) : data.snapshot === null ? (
            <p className="rounded border p-3 text-sm">
              No snapshot is available for this campaign: {reasonText(data.reason ?? "no_snapshot")}.
            </p>
          ) : (
            <CampaignCIDetail ci={data.snapshot.ci} linked={linked} team={data.campaign.team?.id ?? null} version={data.snapshot_version ?? null}
              reviews={data.snapshot.reviews ?? null} />
          ))}
          <Link className={`${anchor} text-sm`} to={back}>‹ Back to the campaign</Link>
        </>
      )}
    </section>
  );
}
