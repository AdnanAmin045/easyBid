"use client";

import Link from "next/link";
import { useState } from "react";
import { ListBody, Pagination, SearchInput, emptyMessage } from "@/components/list";
import { Badge, Button, Empty, Input, Notice, PageHeader, Stat, Textarea } from "@/components/ui";
import {
  api,
  timeAgo,
  useApi,
  usePaged,
  type OutreachReply,
  type OutreachReplyDetail,
  type OutreachSettings,
  type ReplySummary,
} from "@/lib/api";

const FILTERS = [
  { value: "open", label: "Waiting" },
  { value: "done", label: "Handled" },
  { value: "all", label: "Everything" },
];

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

const STATUS_LABEL: Record<string, string> = {
  new: "writing",
  drafted: "draft ready",
  needs_human: "needs you",
  closed: "closed",
  sending: "sending",
  sent: "sent",
  failed: "failed",
  answered: "answered",
  dismissed: "set aside",
};

const STATUS_TONE: Record<string, "gray" | "green" | "amber" | "red" | "blue" | "brand"> = {
  new: "gray",
  drafted: "brand",
  needs_human: "amber",
  closed: "gray",
  sending: "amber",
  sent: "green",
  failed: "red",
  answered: "blue",
  dismissed: "gray",
};

const EDITABLE = ["drafted", "needs_human", "failed"];

function ReplyCard({ reply, onChanged }: { reply: OutreachReply; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [subject, setSubject] = useState(reply.draft_subject);
  const [text, setText] = useState(reply.draft_body);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState<{ tone: "red" | "green"; text: string } | null>(null);
  const detail = useApi<OutreachReplyDetail>(open ? `/outreach/replies/${reply.id}` : null);
  const editable = EDITABLE.includes(reply.status);
  const dirty = subject !== reply.draft_subject || text !== reply.draft_body;

  async function run(name: string, path: string, method = "POST", body?: unknown, done?: string) {
    setBusy(name);
    setMessage(null);
    try {
      const updated = await api<OutreachReply>(path, { method, body });
      setSubject(updated.draft_subject);
      setText(updated.draft_body);
      if (done) setMessage({ tone: "green", text: done });
      onChanged();
    } catch (e) {
      setMessage({ tone: "red", text: (e as Error).message });
    }
    setBusy("");
  }

  async function send() {
    if (dirty) {
      setBusy("save");
      try {
        await api<OutreachReply>(`/outreach/replies/${reply.id}`, { method: "PATCH", body: { draft_subject: subject, draft_body: text } });
      } catch (e) {
        setMessage({ tone: "red", text: (e as Error).message });
        setBusy("");
        return;
      }
    }
    if (!confirm(`Send this reply to ${reply.from_email || reply.email}?`)) {
      setBusy("");
      return;
    }
    await run("send", `/outreach/replies/${reply.id}/send`, "POST", undefined, "Sent.");
  }

  return (
    <div className="rounded-[14px] border border-stone-200 bg-white p-4 shadow-card">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-medium text-stone-900">{reply.recipient_name || reply.email}</span>
            {reply.company && <span className="text-sm text-stone-500">{reply.company}</span>}
            <Badge tone={STATUS_TONE[reply.status] ?? "gray"}>{STATUS_LABEL[reply.status] ?? reply.status}</Badge>
            {reply.intent && <Badge tone="gray">{INTENT_LABEL[reply.intent] ?? reply.intent}</Badge>}
            {reply.auto && <Badge tone="blue">sent automatically</Badge>}
            {reply.auto_safe && reply.status === "drafted" && <Badge tone="green">safe to auto-send</Badge>}
          </div>
          <div className="mt-0.5 text-xs text-stone-500">
            {reply.from_email} · {reply.campaign_name} · {timeAgo(reply.received_at)}
          </div>
        </div>
        <Button className="!px-2.5 !py-1 text-xs" onClick={() => setOpen(!open)}>
          {open ? "Hide conversation" : "Show conversation"}
        </Button>
      </div>

      <div className="mt-3 whitespace-pre-wrap rounded-[10px] bg-stone-50 p-3 text-sm text-stone-800">{reply.body || "(no text)"}</div>
      {reply.reason && <p className="mt-2 text-xs text-stone-500">Assistant: {reply.reason}</p>}
      {reply.error && <p className="mt-2 text-xs text-red-700">{reply.error}</p>}

      {open && (
        <div className="mt-3 space-y-2 border-l-2 border-stone-200 pl-3">
          {detail.loading && <p className="text-xs text-stone-500">Loading…</p>}
          <Notice>{detail.error}</Notice>
          {detail.data?.history.map((t, i) => (
            <div key={i} className="text-sm">
              <div className="text-xs font-medium text-stone-500">
                {t.who === "you" ? "You" : "Them"}
                {t.at ? ` · ${timeAgo(t.at)}` : ""}
              </div>
              <div className="whitespace-pre-wrap text-stone-700">{t.text}</div>
            </div>
          ))}
          {detail.data && detail.data.history.length === 0 && <p className="text-xs text-stone-500">Nothing before this message.</p>}
        </div>
      )}

      {editable && (
        <div className="mt-4 space-y-2">
          <label className="block text-xs font-medium text-stone-600">Your reply (the signature is added when it is sent)</label>
          <Input value={subject} maxLength={500} onChange={(e) => setSubject(e.target.value)} placeholder="Subject" />
          <Textarea rows={7} value={text} onChange={(e) => setText(e.target.value)} placeholder="No draft yet. Write one, or press New draft." />
          {reply.status === "drafted" && reply.send_after && reply.auto_safe && (
            <p className="text-xs text-stone-500">
              Goes out by itself at {new Date(reply.send_after).toLocaleString()} if automatic replies are on. Editing it stops that.
            </p>
          )}
          <Notice tone={message?.tone ?? "red"}>{message?.text}</Notice>
          <div className="flex flex-wrap gap-2">
            <Button variant="primary" loading={busy === "send" || busy === "save"} disabled={!text.trim() || !!busy} onClick={send}>
              Send reply
            </Button>
            <Button loading={busy === "regen"} disabled={!!busy} onClick={() => run("regen", `/outreach/replies/${reply.id}/regenerate`, "POST", undefined, "New draft written.")}>
              New draft
            </Button>
            {dirty && (
              <Button
                loading={busy === "save"}
                disabled={!!busy}
                onClick={() => run("save", `/outreach/replies/${reply.id}`, "PATCH", { draft_subject: subject, draft_body: text }, "Saved.")}
              >
                Save changes
              </Button>
            )}
            <Button disabled={!!busy} onClick={() => run("dismiss", `/outreach/replies/${reply.id}/dismiss`)}>
              Set aside
            </Button>
            <Button
              disabled={!!busy}
              onClick={() => {
                if (confirm(`Never write to ${reply.email} again?`)) void run("stop", `/outreach/replies/${reply.id}/stop`);
              }}
            >
              Do not contact
            </Button>
          </div>
        </div>
      )}
      {!editable && message && <Notice tone={message.tone}>{message.text}</Notice>}
    </div>
  );
}

export default function RepliesPage() {
  const [status, setStatus] = useState("open");
  const { data, error, loading, fetching, setPage, q, search, reload } = usePaged<OutreachReply>("/outreach/replies", { filters: { status } });
  const summary = useApi<ReplySummary>("/outreach/replies/summary");
  const settings = useApi<OutreachSettings>("/outreach/settings");

  function changed() {
    reload();
    summary.reload();
  }

  return (
    <>
      <PageHeader
        title="Replies"
        subtitle="What people answered to your campaigns. The assistant reads the whole conversation and writes the reply; you check it and press Send."
      />
      {settings.data?.reply_mode === "off" && (
        <Notice tone="amber">
          The reply assistant is off, so nothing is read or drafted.{" "}
          <Link href="/email-settings" className="font-medium underline">
            Turn it on in Email settings
          </Link>
        </Notice>
      )}
      {settings.data?.reply_mode === "auto_safe" && (
        <Notice tone="green">Automatic replies are on for plain interest, simple questions and call requests. Everything else waits here for you.</Notice>
      )}

      {summary.data && (
        <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4">
          <Stat label="Waiting for you" value={summary.data.waiting} accent />
          <Stat label="Drafts ready" value={summary.data.drafted} />
          <Stat label="Need your decision" value={summary.data.needs_human} hint="Price, complaints, unclear" />
          <Stat label="Sent in 24 hours" value={summary.data.sent_24h} />
        </div>
      )}

      <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex gap-1.5">
          {FILTERS.map((f) => (
            <Button key={f.value} variant={status === f.value ? "primary" : undefined} className="!px-3 !py-1 text-xs" onClick={() => setStatus(f.value)}>
              {f.label}
            </Button>
          ))}
        </div>
        <SearchInput onSearch={search} placeholder="Search address or text" />
      </div>
      <Notice>{error}</Notice>
      <ListBody loading={loading} fetching={fetching}>
        {data?.total === 0 ? (
          <Empty>{emptyMessage(Boolean(q), status === "open" ? "Nothing is waiting for you." : "No replies here yet.")}</Empty>
        ) : (
          <div className="space-y-3">
            {data?.items.map((r) => (
              // A new draft or status from the server replaces what is shown; unsaved typing survives other reloads.
              <ReplyCard key={`${r.id}:${r.status}:${r.draft_subject}:${r.draft_body.length}`} reply={r} onChanged={changed} />
            ))}
          </div>
        )}
      </ListBody>
      <Pagination data={data} fetching={fetching} onPage={setPage} />
    </>
  );
}
