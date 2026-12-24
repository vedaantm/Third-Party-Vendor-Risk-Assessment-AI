const TIERS: Record<string, { label: string; badge: string; description: string }> = {
  VERIFIED_REGISTRY: {
    label: "Verified",
    badge: "badge-green",
    description: "Registry or SEC filing",
  },
  CORROBORATED: {
    label: "Corroborated",
    badge: "badge-blue",
    description: "Vendor's own published sources",
  },
  SELF_REPORTED_UNVERIFIABLE: {
    label: "Self-reported",
    badge: "badge-amber",
    description: "No independent source",
  },
  CONTRADICTED: {
    label: "Contradicted",
    badge: "badge-red",
    description: "Evidence conflicts",
  },
};

interface Props {
  tiers: Record<string, string> | null | undefined;
  regulations: string[] | null | undefined;
}

export default function CertificationTiers({ tiers, regulations }: Props) {
  const entries = Object.entries(tiers ?? {});
  const regs = regulations ?? [];
  return (
    <div className="card">
      <h2 className="section-title">Certifications and evidence tier</h2>
      {entries.length === 0 ? (
        <p className="mt-2 text-sm text-gray-900">No certifications found.</p>
      ) : (
        <table className="mt-3 w-full text-sm">
          <thead>
            <tr className="border-b border-gray-400 text-left text-13 text-gray-900">
              <th className="pb-2 font-medium">Certification</th>
              <th className="pb-2 font-medium">Evidence</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-300">
            {entries.map(([cert, tier]) => {
              const info = TIERS[tier];
              return (
                <tr key={cert}>
                  <td className="py-2.5 pr-3 align-top font-mono text-13 text-gray-1000">{cert}</td>
                  <td className="py-2.5">
                    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <span className={`badge ${info?.badge ?? "badge-gray"}`} title={info?.description}>
                        {info?.label ?? tier}
                      </span>
                      {info && <span className="text-13 text-gray-900">{info.description}</span>}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
      {regs.length > 0 && (
        <p className="mt-4 border-t border-gray-300 pt-3 text-13 text-gray-900">
          <span className="font-medium text-gray-1000">Regulations disclosed</span> (laws, not certifications):{" "}
          {regs.join(", ")}
        </p>
      )}
    </div>
  );
}
