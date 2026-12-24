import { useEffect, useId, useRef, useState } from "react";
import { searchCompanies } from "../api/client";
import type { CompanyMatch } from "../api/types";
import { CheckCircleIcon } from "./Icons";

/** What the user chose (ADR 0024): a company from the directory, or "not listed". */
export type VendorChoice = { kind: "company"; company: CompanyMatch } | { kind: "unlisted" } | null;

interface Props {
  value: string;
  choice: VendorChoice;
  /** Typing changes the text and clears any choice: the choice was for other text. */
  onChange: (value: string) => void;
  onChoose: (choice: Exclude<VendorChoice, null>, name: string) => void;
  error?: string;
}

const DEBOUNCE_MS = 250;

/** "New York Stock Exchange · IBM · US", or "Registered company · DE". */
export function describeCompany(c: CompanyMatch): string {
  const listing = c.primary_listing ?? c.listings[0] ?? null;
  const parts =
    c.kind === "listed"
      ? [listing ? `${listing.exchange ?? "Listed"} · ${listing.ticker}` : "Listed company"]
      : ["Registered company, not listed"];
  if (c.country) parts.push(c.country);
  if (c.registration_status && c.registration_status !== "ISSUED") parts.push(`LEI ${c.registration_status.toLowerCase()}`);
  return parts.join(" · ");
}

/**
 * Vendor input. The user picks the company from the directory, or says it
 * is not listed: the system never guesses which company a name means. A
 * name can match several companies ("TCS"), or one company that is not
 * the vendor ("Vanta"), so even a single match is the user's to confirm.
 */
export default function CompanySearch({ value, choice, onChange, onChoose, error }: Props) {
  const [results, setResults] = useState<CompanyMatch[]>([]);
  const [searched, setSearched] = useState("");
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(-1);
  const [notice, setNotice] = useState<string | null>(null);
  const skipNextSearch = useRef(false);
  const listId = useId();
  const inputId = useId();
  const choiceId = useId();

  useEffect(() => {
    if (skipNextSearch.current) {
      skipNextSearch.current = false;
      return;
    }
    const q = value.trim();
    if (q.length < 2) {
      setResults([]);
      setSearched("");
      setOpen(false);
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const found = await searchCompanies(q, controller.signal);
        setResults(found.companies);
        setNotice(
          !found.directory.ready
            ? "The company directory is not loaded yet, so listed companies cannot be picked."
            : found.registered_search === "unavailable"
              ? "Registered (non-listed) companies cannot be searched right now."
              : null,
        );
      } catch {
        if (controller.signal.aborted) return;
        setResults([]);
        setNotice("Company search is unavailable. You can still evaluate the vendor as not listed.");
      }
      setSearched(q);
      setOpen(true);
      setActive(-1);
    }, DEBOUNCE_MS);
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [value]);

  const options = searched ? results.length + 1 : 0; // the companies, then "not listed"

  const pick = (index: number) => {
    const company = index < results.length ? results[index]! : null;
    const name = company ? company.name : value.trim();
    // The text the choice puts in the box is not a new search; unchanged
    // text runs no effect, so there is nothing to skip
    skipNextSearch.current = name !== value;
    onChoose(company ? { kind: "company", company } : { kind: "unlisted" }, name);
    setOpen(false);
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLInputElement>) => {
    if (!open || options === 0) return;
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((i) => Math.min(i + 1, options - 1));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((i) => Math.max(i - 1, 0));
    } else if (e.key === "Enter" && active >= 0) {
      e.preventDefault();
      pick(active);
    } else if (e.key === "Escape") {
      setOpen(false);
    }
  };

  const showList = open && options > 0;

  return (
    <div className="relative">
      <label htmlFor={inputId} className="label">
        Vendor
      </label>
      <input
        id={inputId}
        className={`input ${error ? "input-error" : ""}`}
        value={value}
        placeholder="Search listed and registered companies worldwide"
        autoComplete="off"
        role="combobox"
        aria-expanded={showList}
        aria-controls={listId}
        aria-autocomplete="list"
        aria-invalid={Boolean(error)}
        aria-describedby={choice ? choiceId : undefined}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={onKeyDown}
        onFocus={() => options > 0 && !choice && setOpen(true)}
        onBlur={() => setTimeout(() => setOpen(false), 120)}
      />
      {showList && (
        <ul
          id={listId}
          role="listbox"
          className="absolute z-20 mt-1.5 max-h-80 w-full overflow-auto rounded-lg border border-gray-400 bg-background-100 p-1 shadow-menu"
        >
          {results.map((c, i) => (
            <li
              key={c.company_id}
              role="option"
              aria-selected={i === active}
              className={`cursor-pointer rounded-md px-3 py-2 text-sm ${i === active ? "bg-gray-200" : "hover:bg-gray-100"}`}
              onMouseDown={(e) => {
                e.preventDefault();
                pick(i);
              }}
            >
              <span className="block font-medium text-gray-1000">{c.name}</span>
              <span className="block text-13 text-gray-900">{describeCompany(c)}</span>
            </li>
          ))}
          <li
            role="option"
            aria-selected={active === results.length}
            className={`mt-1 cursor-pointer rounded-md px-3 py-2 text-sm shadow-[0_-1px_0_0_rgb(var(--gray-300))] ${
              active === results.length ? "bg-gray-200" : "hover:bg-gray-100"
            }`}
            onMouseDown={(e) => {
              e.preventDefault();
              pick(results.length);
            }}
          >
            <span className="block font-medium text-gray-1000">None of these: “{searched}” is not listed</span>
            <span className="block text-13 text-gray-900">Evaluated by name, without stock-market or SEC data</span>
          </li>
        </ul>
      )}
      {choice && (
        <p
          id={choiceId}
          className="mt-2 flex items-start gap-2 rounded-md border border-gray-400 bg-background-200 px-3 py-2 text-sm text-gray-1000"
          data-testid="vendor-choice"
        >
          <CheckCircleIcon className="mt-0.5 h-4 w-4 shrink-0 text-green-900" />
          <span>
          {choice.kind === "company" ? (
            <>
              Evaluating <strong>{choice.company.name}</strong> ({describeCompany(choice.company)})
            </>
          ) : (
            <>
              Evaluating <strong>{value.trim()}</strong> as a company that is not listed: no stock-market or SEC data
              will be used.
            </>
          )}
          </span>
        </p>
      )}
      {error && <p className="field-error">{error}</p>}
      {!error && notice && <p className="hint">{notice}</p>}
    </div>
  );
}
