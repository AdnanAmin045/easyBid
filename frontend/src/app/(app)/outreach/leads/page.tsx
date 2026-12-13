"use client";

import Link from "next/link";
import { useState } from "react";
import { ListBody, Pagination, SearchInput, emptyMessage } from "@/components/list";
import { Badge, Button, Empty, Field, Input, Loading, Notice, PageHeader, Select, Stat, Textarea } from "@/components/ui";
import { api, download, gmailThreadUrl, timeAgo, useApi, usePaged, type Lead, type LeadDetail, type LeadStage, type LeadSummary } from "@/lib/api";

const STAGES: { value: LeadStage; label: string; tone: "gray" | "brand" | "blue" | "amber" | "green" | "red" }[] = [
  { value: "new", label: "New", tone: "gray" },
  { value: "interested", label: "Interested", tone: "brand" },
  { value: "meeting", label: "Meeting", tone: "blue" },
  { value: "proposal", label: "Proposal sent", tone: "amber" },
  { value: "won", label: "Won", tone: "green" },
  { value: "lost", label: "Lost", tone: "red" },
];
const STAGE = Object.fromEntries(STAGES.map((s) => [s.value, s]));

const INTENT_LABEL: Record<string, string> = {
  interested: "Interested",
  question: "Question",
  meeting_request: "Wants a call",
  pricing: "Asks about price",
  referral: "Points to someone",
  complaint: "Complaint",
  not_interested: "Not interested",
  unsubscribe: "Asked to stop",
  out_of_office: "Automatic",
  other: "Unclear",
};

const money = (v: number) => `$${v.toLocaleString(undefined, { maximumFractionDigits: 0 })}`;

/** A date for <input type="datetime-local">, in the browser's time zone. */
function toLocalInput(iso: string | null): string {
  if (!iso) return "";
  const d = new Date(iso);
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

function inDays(days: number): string {
  const d = new Date();
  d.setDate(d.getDate() + days);
  d.setHours(10, 0, 0, 0);
  return toLocalInput(d.toISOString());
}

function LeadPanel({ lead, onChanged }: { lead: Lead; onChanged: () => void }) {
  const detail = useApi<LeadDetail>(`/outreach/leads/${lead.id}`);
  const original = { stage: lead.stage, notes: lead.notes, value: lead.value === null ? "" : String(lead.value), remind: toLocalInput(lead.remind_at) };
  const [form, setForm] = useState(original);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState("");
  const dirty = (Object.keys(form) as (keyof typeof form)[]).some((k) => form[k] !== original[k]);

  async function save() {
    setBusy(true);
    setError("");
    setSaved("");
    try {
      const value = form.value.trim() === "" ? null : Number(form.value);
      if (value !== null && (Number.isNaN(value) || value < 0)) throw new Error("The value must be a positive number");
      const body: Record<string, unknown> = { notes: form.notes, value, remind_at: form.remind ? new Date(form.remind).toISOString() : null };
      if (form.stage !== lead.stage) body.stage = form.stage;
      await api(`/outreach/leads/${lead.id}`, { method: "PATCH", body });
      setSaved("Saved.");
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
  }

  return (
    <div className="grid gap-5 bg-stone-50 p-4 lg:grid-cols-2">
      <div>
        <p className="mb-2 font-mono text-[10.5px] uppercase tracking-[0.12em] text-stone-500">Conversation</p>
        {detail.error && <Notice>{detail.error}</Notice>}
        {!detail.data ? (
          <Loading label="Loading conversation…" />
        ) : (
          <div className="max-h-[28rem] space-y-2 overflow-y-auto pr-1">
            <div className="rounded-[10px] border border-stone-200 bg-white p-3 text-sm">
              <p className="text-xs text-stone-500">You wrote first{detail.data.first_sent_at ? `, ${timeAgo(detail.data.first_sent_at)}` : ""}</p>
              <p className="font-medium text-stone-900">{detail.data.first_subject || "(campaign email)"}</p>
            </div>
            {detail.data.messages.map((m, i) => (
              <div key={i} className={`rounded-[10px] border p-3 text-sm ${m.direction === "in" ? "border-brand-200 bg-white" : "ml-6 border-stone-200 bg-stone-100"}`}>
                <p className="mb-1 text-xs text-stone-500">
                  {m.direction === "in" ? m.from_email || "They" : "You"} · {timeAgo(m.at)}
                </p>
                <p className="whitespace-pre-wrap leading-relaxed text-stone-700">{m.body || <span className="text-stone-400">(no text)</span>}</p>
              </div>
            ))}
          </div>
        )}
        <div className="mt-3 flex flex-wrap gap-4 text-sm">
          {lead.gmail_thread_id && (
            <a href={gmailThreadUrl(lead.gmail_thread_id)} target="_blank" rel="noreferrer" className="font-medium text-brand-700 hover:underline">
              Open in Gmail
            </a>
          )}
          {lead.open_replies > 0 && (
            <Link href="/outreach/replies" className="font-medium text-brand-700 hover:underline">
              Answer in Replies ({lead.open_replies} waiting)
            </Link>
          )}
          <Link href={`/outreach/campaigns/${lead.campaign_id}`} className="font-medium text-stone-600 hover:underline">
            Campaign: {lead.campaign_name}
          </Link>
        </div>
      </div>

      <div className="space-y-3">
        <Notice>{error}</Notice>
        <Notice tone="green">{saved}</Notice>
        <div className="grid gap-3 sm:grid-cols-2">
          <Field label="Stage" hint={lead.stage_by === "ai" ? "Set by the assistant from what they wrote. Once you choose, it stays yours." : undefined}>
            <Select value={form.stage} onChange={(e) => setForm({ ...form, stage: e.target.value as LeadStage })}>
              {STAGES.map((s) => (
                <option key={s.value} value={s.value}>
                  {s.label}
                </option>
              ))}
            </Select>
          </Field>
          <Field label="Deal value (USD)">
            <Input type="number" min={0} step="any" value={form.value} onChange={(e) => setForm({ ...form, value: e.target.value })} placeholder="e.g. 2500" />
          </Field>
        </div>
        <Field label="Remind me" hint="A Telegram message reaches you at this time, once.">
          <div className="flex flex-wrap items-center gap-2">
            <Input type="datetime-local" className="!w-56" value={form.remind} onChange={(e) => setForm({ ...form, remind: e.target.value })} />
            {[1, 3, 7].map((d) => (
              <Button key={d} className="!px-2.5 !py-1 text-xs" onClick={() => setForm({ ...form, remind: inDays(d) })}>
                {d === 1 ? "Tomorrow" : `In ${d} days`}
              </Button>
            ))}
            {form.remind && (
              <Button className="!px-2.5 !py-1 text-xs" onClick={() => setForm({ ...form, remind: "" })}>
                Clear
              </Button>
            )}
          </div>
        </Field>
        <Field label="Notes" hint="Only you see these: what was agreed, budget, next step.">
          <Textarea rows={5} maxLength={10000} value={form.notes} onChange={(e) => setForm({ ...form, notes: e.target.value })} />
        </Field>
        <Button variant="primary" loading={busy} disabled={busy || !dirty} onClick={save}>
          Save
        </Button>
      </div>
    </div>
  );
}

function LeadRow({ lead, open, onToggle, onChanged }: { lead: Lead; open: boolean; onToggle: () => void; onChanged: () => void }) {
  const stage = STAGE[lead.stage];
  return (
    <>
      <tr className={`cursor-pointer border-t border-stone-100 hover:bg-stone-50 ${lead.reminder_due ? "bg-amber-50/60" : ""}`} onClick={onToggle}>
        <td className="max-w-xs px-5 py-2.5">
          <button type="button" aria-expanded={open} className="block w-full truncate text-left font-medium text-stone-900">
            {lead.name || lead.email}
          </button>
          <span className="block truncate text-xs text-stone-500">{[lead.name ? lead.email : "", lead.company].filter(Boolean).join(" · ") || lead.campaign_name}</span>
        </td>
        <td className="hidden max-w-sm px-3 py-2.5 text-xs text-stone-600 md:table-cell">
          {lead.last_intent && <span className="mr-1.5 font-medium text-stone-800">{INTENT_LABEL[lead.last_intent] ?? lead.last_intent}:</span>}
          <span className="line-clamp-2">{lead.last_message || "—"}</span>
        </td>
        <td className="px-3 py-2.5">
          <Badge tone={stage?.tone}>{stage?.label ?? lead.stage}</Badge>
          {lead.open_replies > 0 && <span className="ml-1.5 text-xs font-medium text-amber-700">{lead.open_replies} to answer</span>}
        </td>
        <td className="hidden whitespace-nowrap px-3 py-2.5 text-right text-xs text-stone-600 sm:table-cell">{lead.value !== null ? money(lead.value) : ""}</td>
        <td className="whitespace-nowrap px-5 py-2.5 text-right font-mono text-xs text-stone-500">
          {lead.remind_at ? (
            <span className={lead.reminder_due ? "font-semibold text-amber-700" : ""} title="Reminder">
              ⏰ {new Date(lead.remind_at).toLocaleDateString()}
            </span>
          ) : (
            timeAgo(lead.last_reply_at)
          )}
        </td>
      </tr>
      {open && (
        <tr>
          <td colSpan={5} className="border-t border-stone-100 p-0">
            <LeadPanel lead={lead} onChanged={onChanged} />
          </td>
        </tr>
      )}
    </>
  );
}

export default function LeadsPage() {
  const [stage, setStage] = useState("active");
  const [due, setDue] = useState(false);
  const [open, setOpen] = useState<number | null>(null);
  const [exportError, setExportError] = useState("");
  const { data, error, loading, fetching, setPage, q, search, reload } = usePaged<Lead>("/outreach/leads", { filters: { stage, due: String(due) } });
  const summary = useApi<LeadSummary>("/outreach/leads/summary");

  function changed() {
    reload();
    summary.reload();
  }

  const filters = [{ value: "active", label: "Open" }, ...STAGES.map((s) => ({ value: s.value, label: s.label })), { value: "all", label: "All" }];

  return (
    <>
      <PageHeader
        title="Leads"
        subtitle="Everyone who answered your campaigns, and where each conversation stands. The assistant sets the stage from what they write; you can always change it."
        action={
          <Button onClick={() => download(`/outreach/leads/export?stage=${stage}`, "leads.csv").catch((e) => setExportError((e as Error).message))}>Export CSV</Button>
        }
      />
      <Notice>{error || exportError}</Notice>

      {summary.data && (
        <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4">
          <Stat label="Open leads" value={summary.data.active} accent hint={`${summary.data.counts.interested} interested, ${summary.data.counts.meeting} meetings`} />
          <Stat label="Reminders due" value={summary.data.due} hint={summary.data.due ? "Highlighted at the top of the list" : "Nothing to chase right now"} />
          <Stat label="Open pipeline" value={money(summary.data.pipeline_value)} hint={`${summary.data.counts.proposal} proposal(s) out`} />
          <Stat label="Won" value={money(summary.data.won_value)} hint={`${summary.data.counts.won} won, ${summary.data.counts.lost} lost`} />
        </div>
      )}

      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap gap-1.5">
          {filters.map((f) => (
            <Button key={f.value} variant={stage === f.value ? "primary" : undefined} className="!px-3 !py-1 text-xs" onClick={() => setStage(f.value)}>
              {f.label}
              {summary.data && f.value in summary.data.counts ? ` (${summary.data.counts[f.value as LeadStage]})` : ""}
            </Button>
          ))}
          <label className="ml-2 inline-flex items-center gap-2 text-xs text-stone-700">
            <input type="checkbox" checked={due} onChange={(e) => setDue(e.target.checked)} className="accent-brand-600" />
            Only reminders due
          </label>
        </div>
        <SearchInput onSearch={search} placeholder="Search name, company, notes" />
      </div>

      <ListBody loading={loading} fetching={fetching}>
        {data?.total === 0 ? (
          <Empty>{emptyMessage(Boolean(q || due || stage !== "active"), "No open leads yet. Everyone who answers a campaign shows up here.")}</Empty>
        ) : (
          <div className="overflow-x-auto rounded-[8px] border border-stone-300/70 bg-white">
            <table className="w-full text-sm">
              <tbody>
                {data?.items.map((l) => (
                  <LeadRow
                    key={`${l.id}:${l.stage}:${l.remind_at}:${l.notes.length}:${l.value}`}
                    lead={l}
                    open={open === l.id}
                    onToggle={() => setOpen(open === l.id ? null : l.id)}
                    onChanged={changed}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </ListBody>
      <Pagination data={data} fetching={fetching} onPage={setPage} />
    </>
  );
}
