"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Badge, Button, Card, Empty, Field, Input, Notice, PageHeader, Select, Spinner, Textarea } from "@/components/ui";
import { gmailThreadUrl, useApi, type GmailStatus, type JobSettings, type Resume } from "@/lib/api";
import * as desk from "@/lib/job-desk";
import type { DeskJob } from "@/lib/job-desk";

const BATCH_SIZE = 20;
const SEPARATOR = /\n\s*---JOB---\s*\n/g;

const busy = (job: DeskJob) => job.stage === "reading" || job.stage === "writing" || job.stage === "sending";
const canWrite = (job: DeskJob) => job.stage === "read" && Boolean(job.to.trim());
const canSend = (job: DeskJob) => job.stage === "draft" && Boolean(job.to.trim() && job.subject.trim() && job.body.trim());

function status(job: DeskJob): { label: string; tone: "green" | "red" | "amber" | "blue" | "brand" | "gray" } {
  if (busy(job)) {
    if (job.waiting) return { label: "in line", tone: "gray" };
    return { label: `${job.stage}…`, tone: "blue" };
  }
  if (job.duplicate) return { label: "already applied", tone: "amber" };
  if (job.error) return { label: "needs attention", tone: "red" };
  if (job.stage === "unread") return { label: "not read", tone: "gray" };
  if (job.stage === "read") return job.to ? { label: "ready to write", tone: "brand" } : { label: "needs an address", tone: "amber" };
  if (job.stage === "draft") return { label: "ready to send", tone: "amber" };
  return { label: "sent", tone: "green" };
}

function ResumeOptions({ resumes }: { resumes: Resume[] | undefined }) {
  return (
    <>
      <option value="">No attachment</option>
      {resumes?.map((r) => (
        <option key={r.id} value={r.id}>
          {r.name}
          {r.is_default ? " (default)" : ""}
        </option>
      ))}
    </>
  );
}

function ReadForm({ job, resumes, deskResume }: { job: DeskJob; resumes: Resume[] | undefined; deskResume: string }) {
  const details = job.details!;
  const set = (changes: Partial<DeskJob>) => desk.update(job.key, changes);
  const chosen = details.emails.find((e) => e.email === job.to);

  return (
    <div className="space-y-4">
      {details.warning && <Notice tone="amber">{details.warning}</Notice>}
      {details.apply_via === "link" && (
        <Notice tone="amber">This posting asks you to apply through a link{details.apply_link ? `: ${details.apply_link}` : ""}. An email may not be read.</Notice>
      )}

      <Field label="Send to">
        <Input type="email" value={job.to} placeholder="hr@company.com" onChange={(e) => set({ to: e.target.value })} />
      </Field>
      {details.emails.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {details.emails.map((e) => (
            <button
              key={e.email}
              type="button"
              onClick={() => set({ to: e.email })}
              className={`flex items-center gap-2 rounded-[8px] border px-2.5 py-1 text-xs ${job.to === e.email ? "border-brand-400 bg-brand-50" : "border-stone-200 hover:border-stone-300"}`}
            >
              {e.email}
              <Badge tone={e.valid ? "green" : "red"}>{e.valid ? "verified" : "invalid"}</Badge>
            </button>
          ))}
        </div>
      )}
      {chosen && !chosen.valid && <p className="text-xs text-red-700">{chosen.reason}</p>}
      {chosen?.applied_before && <p className="text-xs text-amber-800">You applied here on {new Date(chosen.applied_before).toLocaleDateString()}</p>}

      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="Company">
          <Input value={job.company} maxLength={200} onChange={(e) => set({ company: e.target.value })} />
        </Field>
        <Field label="Role">
          <Input value={job.role} maxLength={200} onChange={(e) => set({ role: e.target.value })} />
        </Field>
        <Field label="CC" hint="Optional, comma-separated.">
          <Input value={job.cc} onChange={(e) => set({ cc: e.target.value })} />
        </Field>
        <Field label="Attach CV">
          <Select value={job.resumeId ?? deskResume} onChange={(e) => set({ resumeId: e.target.value })}>
            <ResumeOptions resumes={resumes} />
          </Select>
        </Field>
      </div>

      {details.required_skills.length > 0 && <p className="text-xs text-stone-600">Skills asked for: {details.required_skills.join(", ")}</p>}
      {details.apply_instructions.length > 0 && (
        <ul className="space-y-1 text-xs text-stone-700">
          {details.apply_instructions.map((line) => (
            <li key={line}>› {line}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function DraftForm({ job, resumes, max }: { job: DeskJob; resumes: Resume[] | undefined; max: number }) {
  const set = (changes: Partial<DeskJob>) => desk.update(job.key, changes);
  const locked = job.stage !== "draft";

  return (
    <fieldset disabled={locked} className="min-w-0 space-y-3">
      <div className="grid gap-3 sm:grid-cols-2">
        <Field label="To">
          <Input type="email" value={job.to} onChange={(e) => set({ to: e.target.value, duplicate: "" })} />
        </Field>
        <Field label="CC">
          <Input value={job.cc} onChange={(e) => set({ cc: e.target.value })} />
        </Field>
      </div>
      <Field label="Subject">
        <Input value={job.subject} maxLength={300} onChange={(e) => set({ subject: e.target.value })} />
      </Field>
      <Field label="Message">
        <Textarea rows={14} value={job.body} onChange={(e) => set({ body: e.target.value })} />
      </Field>
      <div className={`text-right font-mono text-[11px] ${job.body.length > max ? "text-red-700" : "text-stone-400"}`}>
        {job.body.length} / {max}
      </div>
      <Field label="Attachment">
        <Select value={job.resumeId ?? ""} onChange={(e) => set({ resumeId: e.target.value })}>
          <ResumeOptions resumes={resumes} />
        </Select>
      </Field>
    </fieldset>
  );
}

function JobCard({
  job,
  open,
  onToggle,
  resumes,
  deskResume,
  max,
}: {
  job: DeskJob;
  open: boolean;
  onToggle: () => void;
  resumes: Resume[] | undefined;
  deskResume: string;
  max: number;
}) {
  const { label, tone } = status(job);
  const title = [job.role, job.company].filter(Boolean).join(" at ") || job.source.split("\n")[0];
  const line = job.stage === "draft" || job.stage === "sending" || job.stage === "sent" ? `${job.to} · ${job.subject}` : job.to;

  return (
    <article className="rounded-[14px] border border-stone-200 bg-white shadow-card">
      <div className="flex flex-wrap items-center gap-3 p-4">
        <button type="button" aria-expanded={open} onClick={onToggle} className="flex min-w-0 flex-1 basis-64 items-center gap-3 text-left">
          <span className="font-mono text-[11px] text-stone-400">#{job.number}</span>
          <span className="min-w-0">
            <span className="block truncate text-sm font-medium text-stone-900">{title}</span>
            {line && <span className="block truncate text-xs text-stone-500">{line}</span>}
          </span>
        </button>
        {busy(job) && !job.waiting && <Spinner className="h-4 w-4 text-brand-600" />}
        <Badge tone={tone}>{label}</Badge>
        {job.stage === "unread" && <Button onClick={() => void desk.read(job.key)}>Read again</Button>}
        {job.stage === "read" && (
          <Button variant="dark" disabled={!canWrite(job)} onClick={() => void desk.write(job.key)}>
            Write email
          </Button>
        )}
        {job.stage === "sending" && job.waiting && <Button onClick={() => desk.cancelSend(job.key)}>Cancel</Button>}
        <Button onClick={onToggle}>{open ? "Close" : job.stage === "draft" ? "Review" : "Open"}</Button>
      </div>

      {(job.error || job.duplicate) && (
        <div className="px-4">
          <Notice>{job.error}</Notice>
          {job.duplicate && (
            <Notice tone="amber">
              {job.duplicate.replace(" Send anyway to confirm.", "")}{" "}
              <button type="button" className="font-semibold underline" onClick={() => void desk.send(job.key, true)}>
                Send anyway
              </button>
            </Notice>
          )}
        </div>
      )}

      {open && (
        <div className="border-t border-stone-200 p-4">
          {job.stage === "read" && <ReadForm job={job} resumes={resumes} deskResume={deskResume} />}
          {job.app && job.stage !== "sent" && <DraftForm job={job} resumes={resumes} max={max} />}
          {job.stage === "sent" && <p className="whitespace-pre-wrap rounded-[8px] bg-stone-50 p-3 text-sm leading-relaxed text-stone-800">{job.body}</p>}
          {!job.app && job.stage !== "read" && <p className="max-h-72 overflow-y-auto whitespace-pre-wrap text-xs leading-relaxed text-stone-600">{job.source}</p>}

          <div className="mt-4 flex flex-wrap items-center gap-3">
            {job.stage !== "sending" && (
              <Button variant="danger" onClick={() => desk.remove(job.key)}>
                Remove from desk
              </Button>
            )}
            {job.app && (
              <Link href={`/jobs/applications/${job.app.id}`} className="text-sm font-medium text-brand-700 hover:underline">
                Follow-ups and full view
              </Link>
            )}
            {job.app?.gmail_thread_id && (
              <a href={gmailThreadUrl(job.app.gmail_thread_id)} target="_blank" rel="noreferrer" className="text-sm font-medium text-brand-700 hover:underline">
                Gmail thread
              </a>
            )}
            <span className="flex-1" />
            {job.stage === "draft" && (
              <>
                <Button onClick={() => void desk.rewrite(job.key)}>Rewrite with AI</Button>
                <Button variant="primary" disabled={!canSend(job)} onClick={() => void desk.send(job.key)}>
                  Send
                </Button>
              </>
            )}
          </div>
        </div>
      )}
    </article>
  );
}

export default function ApplicationDeskPage() {
  const { data: resumes } = useApi<Resume[]>("/jobs/resumes");
  const { data: gmail } = useApi<GmailStatus>("/jobs/gmail");
  const { data: jobSettings } = useApi<JobSettings>("/jobs/settings");
  const { jobs, settings } = desk.useDesk();
  const [text, setText] = useState("");
  const [note, setNote] = useState("");
  const [openKey, setOpenKey] = useState("");

  useEffect(() => desk.resume(), []);

  const postings = text.split(SEPARATOR).map((part) => part.trim()).filter(Boolean);
  const valid = postings.length > 0 && postings.length <= BATCH_SIZE && postings.every((part) => part.length >= 20 && part.length <= 30000);
  const deskResume = settings.resumeId ?? String(resumes?.find((r) => r.is_default)?.id ?? "");
  // A card already applied to, or with an address that failed the check, is left for you to decide on.
  const writable = jobs.filter((job) => {
    const email = job.details?.emails.find((e) => e.email === job.to);
    return canWrite(job) && !job.error && !email?.applied_before && email?.valid !== false;
  });
  const sendable = jobs.filter((job) => canSend(job) && !job.error && !job.duplicate);
  const sentCount = jobs.filter((job) => job.stage === "sent").length;
  const working = jobs.filter(busy).length;

  function addPostings() {
    if (!valid) return;
    const added = desk.add(postings);
    setNote(added < postings.length ? "A posting that is already on the desk was skipped." : "");
    setText("");
  }

  function sendAll() {
    const list = sendable.map((job) => `#${job.number}  ${job.to}`).join("\n");
    if (confirm(`Send ${sendable.length} application(s)?\n\n${list}`)) sendable.forEach((job) => void desk.send(job.key));
  }

  return (
    <>
      <PageHeader
        title="Application desk"
        subtitle="Paste a posting and add it, then paste the next one straight away. Each card is read, written and sent on its own, while the others carry on."
      />

      <Card className="mb-5">
        <Textarea
          rows={7}
          value={text}
          aria-label="Job description"
          placeholder="Paste a job description, then press Ctrl+Enter. To add several at once, separate them with a line containing ---JOB---"
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
              e.preventDefault();
              addPostings();
            }
          }}
        />
        <div className="mt-3 flex flex-wrap items-end gap-3">
          <label className="block w-56">
            <span className="mb-1 block text-xs font-medium text-stone-600">CV to attach</span>
            <Select value={deskResume} onChange={(e) => desk.setSettings({ resumeId: e.target.value })}>
              <ResumeOptions resumes={resumes} />
            </Select>
          </label>
          {(gmail?.accounts.length ?? 0) > 1 && (
            <label className="block w-64">
              <span className="mb-1 block text-xs font-medium text-stone-600">Send from</span>
              <Select value={settings.accountId} onChange={(e) => desk.setSettings({ accountId: e.target.value })}>
                <option value="">Default ({gmail?.accounts.find((a) => a.is_default)?.email})</option>
                {gmail?.accounts.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.email}
                  </option>
                ))}
              </Select>
            </label>
          )}
          <label className="flex items-center gap-2 py-2 text-sm text-stone-700">
            <input type="checkbox" className="accent-brand-600" checked={settings.autoWrite} onChange={(e) => desk.setSettings({ autoWrite: e.target.checked })} />
            Write the email as soon as a posting is read
          </label>
          <span className="flex-1" />
          <Button variant="primary" disabled={!valid} onClick={addPostings}>
            {postings.length > 1 ? `Add and read ${postings.length}` : "Add and read"}
          </Button>
        </div>
        {postings.length > BATCH_SIZE && <p className="mt-2 text-xs text-red-700">At most {BATCH_SIZE} postings at once.</p>}
        {note && <p className="mt-2 text-xs text-amber-800">{note}</p>}
      </Card>

      {gmail && !gmail.connected && (
        <Notice tone="amber">
          No mailbox is connected, so nothing can be sent yet. <Link href="/email-settings" className="underline">Email settings</Link>
        </Notice>
      )}

      {jobs.length === 0 ? (
        <Empty>No postings on the desk. Nothing is ever sent until you press Send.</Empty>
      ) : (
        <>
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <span className="text-sm text-stone-600">
              {jobs.length} on the desk · {working} working · {sendable.length} ready to send · {sentCount} sent
            </span>
            <span className="flex-1" />
            {writable.length > 1 && <Button onClick={() => writable.forEach((job) => void desk.write(job.key))}>Write all ({writable.length})</Button>}
            {sendable.length > 1 && (
              <Button variant="primary" onClick={sendAll}>
                Send all ({sendable.length})
              </Button>
            )}
            {sentCount > 0 && <Button onClick={desk.clearSent}>Clear sent</Button>}
          </div>
          <div className="space-y-3">
            {jobs.map((job) => (
              <JobCard
                key={job.key}
                job={job}
                open={openKey === job.key}
                onToggle={() => setOpenKey(openKey === job.key ? "" : job.key)}
                resumes={resumes}
                deskResume={deskResume}
                max={jobSettings?.email_max_chars ?? 2500}
              />
            ))}
          </div>
        </>
      )}
    </>
  );
}
