import type { OfacStatus } from "../api/types";
import { CheckCircleIcon, ErrorIcon, WarningIcon } from "./Icons";

interface Props {
  status: OfacStatus | string | null | undefined;
  matches?: string[] | null;
  /** Shown when status is null, e.g. saved reports that don't store it. */
  missingNote?: string;
}

type Tone = "clear" | "match" | "screen";

const TONE: Record<Tone, { note: string; icon: typeof CheckCircleIcon; iconClass: string }> = {
  clear: { note: "note-success", icon: CheckCircleIcon, iconClass: "text-green-900" },
  match: { note: "note-error", icon: ErrorIcon, iconClass: "text-red-900" },
  screen: { note: "note-warning", icon: WarningIcon, iconClass: "text-amber-900" },
};

/**
 * Sanctions screening result. Only "clear" is ever shown as clear —
 * possible_match, unavailable, null and any unrecognised value all read
 * as needing manual screening (or, for "match", as a confirmed match).
 */
export default function OfacBanner({ status, matches, missingNote }: Props) {
  let tone: Tone;
  let title: string;
  let detail: string;

  switch (status) {
    case "clear":
      tone = "clear";
      title = "OFAC screening: clear";
      detail = "The vendor name did not match any entry on the OFAC SDN list.";
      break;
    case "match":
      tone = "match";
      title = "OFAC sanctions match";
      detail = "The vendor name matches an entry on the OFAC SDN list. Do not engage this vendor.";
      break;
    case "possible_match":
      tone = "screen";
      title = "Needs manual screening — possible OFAC match";
      detail =
        "The vendor name overlaps SDN list entries, or matches one exactly but is too short or generic to " +
        "confirm on name alone. A compliance officer must confirm or clear it.";
      break;
    case "unavailable":
      tone = "screen";
      title = "Needs manual screening — OFAC screening not completed";
      detail = "The SDN list could not be checked. Screen this vendor manually before proceeding.";
      break;
    default:
      tone = "screen";
      title = "Needs manual screening — OFAC status not reported";
      detail = missingNote ?? "No sanctions screening result is available. Screen this vendor manually.";
  }

  const list = matches ?? [];
  const { note, icon: Icon, iconClass } = TONE[tone];

  return (
    <section
      role={tone === "clear" ? "status" : "alert"}
      aria-label="OFAC sanctions screening"
      data-ofac-tone={tone}
      className={`note ${note}`}
    >
      <Icon className={`note-icon ${iconClass}`} />
      <div className="min-w-0">
        <h2 className="font-semibold">{title}</h2>
        <p className="mt-1">{detail}</p>
        {list.length > 0 && (
          <div className="mt-3">
            <p className="text-xs font-medium opacity-80">SDN entries</p>
            <ul className="mt-1 space-y-1" aria-label="OFAC SDN matches">
              {list.map((m) => (
                <li key={m} className="break-words font-mono text-xs leading-relaxed">
                  {m}
                </li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </section>
  );
}
