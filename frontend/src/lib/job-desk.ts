"use client";

/**
 * The application desk: many job postings, each read, written and sent on its own.
 *
 * It lives outside React so the work carries on while you are on another page, and it is saved in
 * localStorage so a reload does not lose the cards.
 */

import { useSyncExternalStore } from "react";
import { api, type Application, type Extraction, type Resume } from "@/lib/api";

export type Stage = "unread" | "reading" | "read" | "writing" | "draft" | "sending" | "sent";

export interface DeskJob {
  key: string;
  number: number;
  source: string;
  stage: Stage;
  /** In line for its turn; nothing has gone to the server yet. */
  waiting: boolean;
  error: string;
  /** The server's warning that this was already applied to; sending needs a second confirmation. */
  duplicate: string;
  details: Extraction | null;
  company: string;
  role: string;
  to: string;
  cc: string;
  /** null: the desk's choice. "": no attachment. */
  resumeId: string | null;
  /** The Gmail chosen when Send was pressed. "": the default one. */
  accountId: string;
  app: Application | null;
  subject: string;
  body: string;
}

export interface DeskSettings {
  autoWrite: boolean;
  /** null: the default CV. "": no attachment. */
  resumeId: string | null;
  accountId: string;
}

interface Desk {
  jobs: DeskJob[];
  settings: DeskSettings;
}

const STORAGE_KEY = "job_desk";
const EMPTY: Desk = { jobs: [], settings: { autoWrite: false, resumeId: null, accountId: "" } };

let desk: Desk = EMPTY;
let loaded = false;
const listeners = new Set<() => void>();
/** Cards with a request running or queued in this tab. */
const running = new Set<string>();

function snapshot(): Desk {
  if (!loaded && typeof window !== "undefined") {
    loaded = true;
    try {
      const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "null") as Desk | null;
      if (saved) desk = { jobs: saved.jobs, settings: { ...EMPTY.settings, ...saved.settings } };
    } catch {
      // A damaged save starts an empty desk.
    }
  }
  return desk;
}

function commit(next: Desk) {
  desk = next;
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  } catch {
    // Storage full: the desk still works until the tab is closed.
  }
  listeners.forEach((listener) => listener());
}

const find = (key: string) => snapshot().jobs.find((job) => job.key === key);

export function update(key: string, changes: Partial<DeskJob>) {
  commit({ ...snapshot(), jobs: snapshot().jobs.map((job) => (job.key === key ? { ...job, ...changes } : job)) });
}

export function setSettings(changes: Partial<DeskSettings>) {
  commit({ ...snapshot(), settings: { ...snapshot().settings, ...changes } });
}

export function remove(key: string) {
  commit({ ...snapshot(), jobs: snapshot().jobs.filter((job) => job.key !== key) });
}

export function clearSent() {
  commit({ ...snapshot(), jobs: snapshot().jobs.filter((job) => job.stage !== "sent") });
}

export function useDesk(): Desk {
  return useSyncExternalStore(
    (listener) => {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    snapshot,
    () => EMPTY,
  );
}

/** At most `limit` tasks at a time; the rest wait their turn in order. */
function lane(limit: number) {
  let active = 0;
  const queue: (() => void)[] = [];
  return async (task: () => Promise<void>) => {
    if (active >= limit) await new Promise<void>((resolve) => queue.push(resolve));
    else active++;
    try {
      await task();
    } finally {
      const next = queue.shift();
      if (next) next();
      else active--;
    }
  };
}

const reading = lane(3);
const writing = lane(2);
// One at a time: the daily limit and the "already applied" check only see emails that have finished sending.
const sending = lane(1);

/** Puts a card in a lane. The task is dropped if the card was removed or cancelled while it waited. */
async function run(key: string, stage: Stage, inLane: ReturnType<typeof lane>, task: (job: DeskJob) => Promise<void>) {
  running.add(key);
  update(key, { stage, waiting: true, error: "", duplicate: "" });
  await inLane(async () => {
    const job = find(key);
    if (!job || job.stage !== stage || !job.waiting) return;
    update(key, { waiting: false });
    await task({ ...job, waiting: false });
  });
  running.delete(key);
}

// --- reading --------------------------------------------------------------------

export async function read(key: string) {
  let ready = false;
  await run(key, "reading", reading, async (job) => {
    try {
      const details = await api<Extraction>("/jobs/extract", { method: "POST", body: { text: job.source } });
      const email = details.emails.find((e) => e.valid);
      update(key, {
        stage: "read",
        details,
        company: details.company,
        role: details.role,
        to: (email ?? details.emails[0])?.email ?? "",
      });
      // Anything that needs a decision from you is never written automatically.
      ready = Boolean(email && !email.applied_before && details.apply_via !== "link");
    } catch (e) {
      update(key, { stage: "unread", error: (e as Error).message });
    }
  });
  if (ready && snapshot().settings.autoWrite && find(key)?.stage === "read") await write(key);
}

export function add(sources: string[]) {
  const known = new Set(snapshot().jobs.map((job) => job.source));
  let number = Math.max(0, ...snapshot().jobs.map((job) => job.number));
  const added: DeskJob[] = [];
  for (const source of sources) {
    if (known.has(source)) continue;
    known.add(source);
    added.push({
      key: `${Date.now()}-${++number}`,
      number,
      source,
      stage: "reading",
      waiting: true,
      error: "",
      duplicate: "",
      details: null,
      company: "",
      role: "",
      to: "",
      cc: "",
      resumeId: null,
      accountId: "",
      app: null,
      subject: "",
      body: "",
    });
  }
  commit({ ...snapshot(), jobs: [...[...added].reverse(), ...snapshot().jobs] });
  added.forEach((job) => void read(job.key));
  return added.length;
}

// --- writing --------------------------------------------------------------------

const splitCc = (cc: string) => cc.split(",").map((s) => s.trim()).filter(Boolean);

/** What the card holds once the server has a version of the draft. */
function fromApplication(app: Application): Partial<DeskJob> {
  return {
    app,
    stage: app.status === "sent" ? "sent" : app.status === "sending" ? "sending" : "draft",
    waiting: false,
    company: app.company,
    role: app.role,
    to: app.to_email,
    cc: app.cc.join(", "),
    resumeId: app.resume_id ? String(app.resume_id) : "",
    subject: app.subject,
    body: app.body,
    error: app.status === "failed" ? (app.error ?? "") : "",
  };
}

export function isEdited(job: DeskJob): boolean {
  const app = job.app;
  if (!app) return false;
  return (
    job.to !== app.to_email ||
    job.cc !== app.cc.join(", ") ||
    job.subject !== app.subject ||
    job.body !== app.body ||
    job.resumeId !== (app.resume_id ? String(app.resume_id) : "")
  );
}

async function saveEdits(job: DeskJob): Promise<Application> {
  if (!job.app) throw new Error("This card has no draft yet");
  if (!isEdited(job)) return job.app;
  const app = await api<Application>(`/jobs/applications/${job.app.id}`, {
    method: "PATCH",
    body: {
      to_email: job.to,
      cc: splitCc(job.cc),
      subject: job.subject,
      body: job.body,
      ...(job.resumeId ? { resume_id: Number(job.resumeId) } : { clear_resume: true }),
    },
  });
  update(job.key, { app });
  return app;
}

export async function write(key: string) {
  await run(key, "writing", writing, async (job) => {
    try {
      let resumeId = job.resumeId ?? snapshot().settings.resumeId;
      // Asked here, not taken from the page, so a CV is never left off because the list had not loaded yet.
      if (resumeId === null) {
        const resumes = await api<Resume[]>("/jobs/resumes");
        resumeId = String(resumes.find((r) => r.is_default)?.id ?? "");
      }
      const app = await api<Application>("/jobs/applications", {
        method: "POST",
        body: {
          source_text: job.source,
          details: { ...job.details, company: job.company, role: job.role },
          to_email: job.to.trim(),
          cc: splitCc(job.cc),
          resume_id: resumeId ? Number(resumeId) : null,
        },
      });
      update(key, fromApplication(app));
    } catch (e) {
      update(key, { stage: "read", error: (e as Error).message });
    }
  });
}

export async function rewrite(key: string) {
  await run(key, "writing", writing, async (job) => {
    try {
      const saved = await saveEdits(job);
      update(key, fromApplication(await api<Application>(`/jobs/applications/${saved.id}/rewrite`, { method: "POST" })));
    } catch (e) {
      update(key, { stage: "draft", error: (e as Error).message });
    }
  });
}

// --- sending --------------------------------------------------------------------

export async function send(key: string, allowDuplicate = false) {
  update(key, { accountId: snapshot().settings.accountId });
  await run(key, "sending", sending, async (job) => {
    try {
      const saved = await saveEdits(job);
      const app = await api<Application>(`/jobs/applications/${saved.id}/send`, {
        method: "POST",
        body: { allow_duplicate: allowDuplicate, gmail_account_id: job.accountId ? Number(job.accountId) : null },
      });
      update(key, fromApplication(app));
    } catch (e) {
      const message = (e as Error).message;
      if (message.startsWith("duplicate: ")) {
        update(key, { stage: "draft", duplicate: message.slice("duplicate: ".length) });
        return;
      }
      // A dropped connection can hide a send that worked, so the server has the last word.
      const current = job.app ? await api<Application>(`/jobs/applications/${job.app.id}`).catch(() => null) : null;
      if (current?.status === "sent") update(key, fromApplication(current));
      else update(key, { stage: "draft", error: message });
    }
  });
}

export function cancelSend(key: string) {
  const job = find(key);
  if (job?.stage === "sending" && job.waiting) update(key, { stage: "draft", waiting: false });
}

// --- after a reload or a visit to another page -----------------------------------

async function refresh(job: DeskJob) {
  try {
    const app = await api<Application>(`/jobs/applications/${job.app!.id}`);
    const now = find(job.key);
    if (!now || running.has(job.key)) return;
    // Unsaved edits in the card win over the server's copy of a draft.
    if (app.status !== "sent" && isEdited(now)) return;
    update(job.key, { ...fromApplication(app), duplicate: now.duplicate, error: now.error });
  } catch (e) {
    if ((e as Error).message === "Application not found") remove(job.key);
  }
}

/** Picks up cards whose request was lost with a reload, and drafts that were changed on another page. */
export function resume() {
  for (const job of snapshot().jobs) {
    if (running.has(job.key)) continue;
    if (job.stage === "reading") void read(job.key);
    else if (job.stage === "writing" && job.app) update(job.key, { stage: "draft", waiting: false });
    else if (job.stage === "writing")
      update(job.key, {
        stage: "read",
        waiting: false,
        error: job.waiting ? "" : "The page was reloaded while this was being written. Check Applications for the draft before writing again.",
      });
    else if (job.stage === "sending" && job.waiting) update(job.key, { stage: "draft", waiting: false });
    else if ((job.stage === "sending" || job.stage === "draft") && job.app) void refresh(job);
  }
}
