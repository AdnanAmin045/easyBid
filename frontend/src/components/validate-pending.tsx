"use client";

import { useState } from "react";
import { Button, Notice } from "@/components/ui";
import { api, type ValidateResult } from "@/lib/api";

/** Checks the addresses still waiting for their first email and removes the ones that would bounce. */
export function ValidatePending({ campaignId, onDone }: { campaignId?: number; onDone?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<ValidateResult | null>(null);
  const scope = campaignId ? "this campaign" : "every campaign";

  async function run() {
    if (!confirm(`Check every waiting address in ${scope} and remove the ones that would bounce? Nobody already written to is touched.`)) return;
    setBusy(true);
    setError("");
    setResult(null);
    try {
      const path = campaignId ? `/outreach/campaigns/${campaignId}/recipients/validate` : "/outreach/recipients/validate";
      setResult(await api<ValidateResult>(path, { method: "POST" }));
      onDone?.();
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
  }

  return (
    <>
      <Button loading={busy} onClick={run} title="Removes waiting addresses that cannot receive mail: bad format, no mail server, throwaway inboxes, misspelt domains">
        {busy ? "Checking…" : "Remove bad waiting emails"}
      </Button>
      {(error || result) && (
        <div className="basis-full">
          <Notice>{error}</Notice>
          {result && (
            <div className="rounded-[10px] bg-stone-50 p-3 text-sm text-stone-700">
              <p>
                Checked <b>{result.checked}</b> waiting address(es): <b>{result.removed}</b> removed because they would bounce
                {result.unverified > 0 && <>, <b>{result.unverified}</b> could not be checked now and are checked again right before sending</>}.
              </p>
              {result.removed_list.length > 0 && (
                <ul className="mt-2 max-h-40 space-y-0.5 overflow-y-auto font-mono text-xs text-stone-600">
                  {result.removed_list.map((r) => (
                    <li key={`${r.campaign_id}-${r.email}`}>
                      {r.email}
                      {campaignId ? "" : ` (${r.campaign})`}: {r.reason}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}
        </div>
      )}
    </>
  );
}
