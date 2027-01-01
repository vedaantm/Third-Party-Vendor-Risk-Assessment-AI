import type { InjectionCheck } from "../api/types";
import { WarningIcon } from "./Icons";

interface Props {
  check: InjectionCheck | null | undefined;
}

/**
 * What the prompt-injection check left out (ADR 0046). Shown only when it
 * matters: passages were dropped, the check could not run, or it is off.
 * A clean check and results from before it show nothing.
 */
export default function InjectionBanner({ check }: Props) {
  if (!check) return null;
  const findings = check.findings ?? [];
  let title: string;
  let detail: string;
  if (findings.length > 0) {
    title = "Possible prompt injection — left out of the analysis";
    detail =
      `${findings.length} passage${findings.length === 1 ? "" : "s"} of vendor-controlled text read like ` +
      "instructions to an AI model, so the AI never saw them. Read them before deciding.";
  } else if (check.status === "unavailable") {
    title = "Prompt-injection check did not run";
    detail = "Text from the vendor's pages and the news reached the analysis unchecked. Review it before deciding.";
  } else if (check.status === "off") {
    title = "Prompt-injection check is switched off";
    detail = "This server does not screen outside text for instructions to the AI.";
  } else {
    return null;
  }
  return (
    <section role="alert" aria-label="Prompt-injection check" className="note note-warning">
      <WarningIcon className="note-icon text-amber-900" />
      <div className="min-w-0">
        <h2 className="font-semibold">{title}</h2>
        <p className="mt-1">{detail}</p>
        {findings.length > 0 && (
          <ul className="mt-3 space-y-2" aria-label="Passages left out">
            {findings.map((f, i) => (
              <li key={`${f.where}-${i}`} className="text-xs leading-relaxed">
                <span className="font-medium">
                  {f.source}
                  {f.where ? `: ${f.where}` : ""}
                </span>
                <span className="block break-words font-mono opacity-80">{f.excerpt}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}
