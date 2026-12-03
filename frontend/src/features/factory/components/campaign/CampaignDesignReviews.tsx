import type { CampaignDesignNote, CampaignDesignReview } from "@/types/factory";
import { ROW, Section } from "./SectionShell";

const linkStyle = "text-primary underline underline-offset-2";
const githubRepo = (repo: string) => `https://github.com/${repo.split("/").map(encodeURIComponent).join("/")}`;

export function DesignIssueLink({ repo, number }: { repo: string; number: number | null }) {
  return number === null ? <strong>{repo}</strong>
    : <a className={linkStyle} href={`${githubRepo(repo)}/issues/${number}`}>{repo}#{number}</a>;
}

const verdicts = { matches: "Matches", differs: "Differs", missing: "Missing" };

export function CampaignDesignNotes({ notes }: { notes?: CampaignDesignNote[] | null }) {
  if (!notes?.length) return null;
  return (
    <ul aria-label="Design review notes" className="space-y-2 text-sm wrap-anywhere">
      {notes.map(({ repo, issue_number, kind, acceptance_reason }) => (
        <li key={`${repo}:${issue_number}:${kind}`}>
          <DesignIssueLink repo={repo} number={issue_number} /> · {kind === "delivery_accepted"
            ? <><strong>Director accepted the undelivered feature.</strong> {acceptance_reason}</>
            : <><strong>Design review not applicable.</strong> The issue closed with no recorded reference.</>}
        </li>
      ))}
    </ul>
  );
}

export function CampaignDesignReviews({ reviews, notes }: {
  reviews?: CampaignDesignReview[] | null; notes?: CampaignDesignNote[] | null;
}) {
  if (!reviews?.length && !notes?.length) return null;
  return (
    <Section id="campaign-design-reviews" title="Design reviews" surface="detail">
      <CampaignDesignNotes notes={notes} />
      {reviews?.map((review) => {
        const repo = `${review.repo_owner}/${review.repo_name}`;
        return (
          <article key={review.id} className={`${ROW} space-y-2 text-sm wrap-anywhere`}>
            <h4 className="font-semibold"><DesignIssueLink repo={repo} number={review.source_issue_number} /> · {verdicts[review.verdict]}</h4>
            <p>
              Reviewed build <a className={linkStyle} href={`${githubRepo(repo)}/commit/${review.reviewed_head_sha}`}>
                {review.reviewed_head_sha.slice(0, 8)}
              </a>
            </p>
            <ul aria-label="Evidence" className="flex flex-wrap gap-x-3 gap-y-1">
              {review.evidence.map(({ kind, url, viewport }) => (
                <li key={`${kind}:${viewport}:${url}`}>
                  <a className={linkStyle} href={url}>{kind === "screenshot" ? `Screenshot at ${viewport}px` : "Output evidence"}</a>
                </li>
              ))}
            </ul>
            {review.findings.length > 0 && (
              <ul aria-label="Design findings" className="list-disc space-y-2 pl-5">
                {review.findings.map((finding) => (
                  <li key={finding.id}>
                    <p><strong>{finding.element}</strong> · {finding.kind} · {finding.severity}</p>
                    <p>{finding.detail}</p>
                    {finding.accepted_at && <p>Director accepted: {finding.acceptance_reason}</p>}
                    {finding.followup_issue_number !== null && (
                      <p>Follow-up <DesignIssueLink repo={repo} number={finding.followup_issue_number} /></p>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </article>
        );
      })}
    </Section>
  );
}
