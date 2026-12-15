import { useId, useState } from "react";
import { Button } from "@/components/ui/button";
import { DOC_PATHS, docsUrl } from "@/lib/constants";
import { Textarea } from "@/components/ui/textarea";
import {
  appendTemplate,
  findUnresolved,
  resolveCharterTemplate,
  type CharterRole,
  type CharterTemplateValues,
} from "./charterTemplates";

// #1309: one charter field with Start from a template. Part A (#1113) owns the templates and the resolver.
// The page is on the release branch. It is not on master until the release merges there.
const CHARTER_DOCS_URL = docsUrl(DOC_PATHS.charterTemplates);

interface CharterFieldProps {
  role: CharterRole;
  values: CharterTemplateValues;
  value: string;
  onChange: (value: string) => void;
}

export function CharterTemplateSources({ values }: { values: CharterTemplateValues }) {
  return (
    <dl className="space-y-1 text-sm">
      <div className="flex flex-wrap gap-x-2"><dt>Review hold label</dt><dd>{values.hold_label ?? "Unavailable"}</dd></div>
      <div className="flex flex-wrap gap-x-2"><dt>Team Supervisor</dt><dd>{values.supervisor_address ?? "Unavailable"}</dd></div>
    </dl>
  );
}

/** A field never replaces text: an empty field is filled, and a field with text asks before it appends. */
export function CharterField({ role, values, value, onChange }: CharterFieldProps) {
  const id = useId();
  const [asking, setAsking] = useState(false);
  const unresolved = findUnresolved(value);
  const template = () => resolveCharterTemplate(role, values);

  return (
    <div className="space-y-2">
      <label htmlFor={id} className="block text-sm font-medium">Charter</label>
      <Textarea id={id} rows={6} value={value} onChange={(event) => { setAsking(false); onChange(event.target.value); }} />
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" variant="outline" size="sm" onClick={() => (value === "" ? onChange(template()) : setAsking(true))}>
          Start from a template
        </Button>
        <a className="text-sm underline" href={CHARTER_DOCS_URL} target="_blank" rel="noreferrer">About the charter templates</a>
      </div>
      {asking && (
        <div className="space-y-2 rounded border p-3 text-sm" aria-live="polite">
          <p>Append the template below your text?</p>
          <div className="flex gap-2">
            <Button type="button" size="sm" onClick={() => { onChange(appendTemplate(value, template())); setAsking(false); }}>Append</Button>
            <Button type="button" variant="outline" size="sm" onClick={() => setAsking(false)}>Cancel</Button>
          </div>
        </div>
      )}
      {unresolved.length > 0 && (
        <p role="status" className="rounded border border-amber-500/60 p-2 text-sm">
          Unresolved placeholders: {unresolved.map((name) => `{{${name}}}`).join(", ")}. Replace each one with a real value in the text.
        </p>
      )}
    </div>
  );
}
