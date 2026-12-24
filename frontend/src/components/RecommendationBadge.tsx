import type { Recommendation } from "../api/types";

const STYLES: Record<Recommendation, { box: string; dot: string }> = {
  APPROVE: { box: "border-green-400 bg-green-100 text-green-1000", dot: "bg-green-700" },
  REVIEW: { box: "border-amber-400 bg-amber-100 text-amber-1000", dot: "bg-amber-700" },
  REJECT: { box: "border-red-400 bg-red-100 text-red-1000", dot: "bg-red-700" },
};

const UNKNOWN = { box: "border-gray-400 bg-gray-100 text-gray-1000", dot: "bg-gray-700" };

export default function RecommendationBadge({
  value,
  size = "md",
}: {
  value: Recommendation | string | null | undefined;
  size?: "sm" | "md";
}) {
  const known = value === "APPROVE" || value === "REVIEW" || value === "REJECT";
  const style = known ? STYLES[value] : UNKNOWN;
  const sizing = size === "sm" ? "h-6 gap-1.5 px-2 text-xs" : "h-8 gap-2 px-3 text-13";
  return (
    <span
      className={`inline-flex items-center whitespace-nowrap rounded-full border font-semibold tracking-wide ${style.box} ${sizing}`}
    >
      <span aria-hidden="true" className={`h-1.5 w-1.5 rounded-full ${style.dot}`} />
      {known ? value : "NO DECISION"}
    </span>
  );
}
