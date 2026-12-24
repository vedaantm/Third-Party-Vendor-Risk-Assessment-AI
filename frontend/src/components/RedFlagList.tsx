import { agentLabel, splitRedFlag } from "../lib/agents";

export default function RedFlagList({ flags }: { flags: string[] | null | undefined }) {
  const list = flags ?? [];
  return (
    <div className="card">
      <h2 className="section-title">
        Red flags <span className="font-normal tabular-nums text-gray-900">({list.length})</span>
      </h2>
      {list.length === 0 ? (
        <p className="mt-2 text-sm text-gray-900">None reported.</p>
      ) : (
        <ul className="mt-3 divide-y divide-gray-300" aria-label="Red flags">
          {list.map((flag, i) => {
            const { agent, text } = splitRedFlag(flag);
            return (
              <li key={`${i}-${flag}`} className="flex items-start gap-3 py-3 text-sm first:pt-1 last:pb-0">
                {agent && <span className="badge badge-gray mt-px">{agentLabel(agent)}</span>}
                <span className="leading-6 text-gray-1000">{text}</span>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
