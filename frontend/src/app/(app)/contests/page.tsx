"use client";

import { useState } from "react";
import { ListBody, Pagination, SearchInput, emptyMessage } from "@/components/list";
import { Badge, Button, Card, Empty, Field, Input, Notice, PageHeader, Select, Stat, Textarea } from "@/components/ui";
import { api, timeAgo, useApi, usePaged, type Contest, type ContestOption, type ContestSettings, type ContestSummary } from "@/lib/api";

const VIEWS = [
  { value: "open", label: "Open" },
  { value: "drafted", label: "Draft ready" },
  { value: "entered", label: "Entered" },
  { value: "dismissed", label: "Set aside" },
  { value: "all", label: "Everything" },
];

const CATEGORIES = ["Design, Media & Architecture", "Writing & Content", "Websites, IT & Software", "Sales & Marketing"];

const STATUS_TONE = { new: "gray", drafted: "brand", submitted: "blue", won: "green", lost: "gray", dismissed: "gray" } as const;

function timeLeft(iso: string | null): string {
  if (!iso) return "no end date";
  const hours = (new Date(iso).getTime() - Date.now()) / 3_600_000;
  if (hours <= 0) return "ended";
  return hours < 48 ? `${Math.ceil(hours)} h left` : `${Math.floor(hours / 24)} d left`;
}

const svgUrl = (svg: string) => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;

function save(href: string, filename: string) {
  const link = document.createElement("a");
  link.href = href;
  link.download = filename;
  link.click();
}

/** Draws the SVG on a canvas at least 2000 px wide and saves it as a PNG. */
function savePng(svg: string, filename: string, onError: () => void) {
  const root = new DOMParser().parseFromString(svg, "image/svg+xml").documentElement;
  const box = (root.getAttribute("viewBox") ?? "").split(/[\s,]+/).map(Number);
  const width = box[2] || parseFloat(root.getAttribute("width") ?? "") || 1000;
  const height = box[3] || parseFloat(root.getAttribute("height") ?? "") || 1000;
  const scale = Math.max(2000 / width, 1);
  root.setAttribute("width", String(width * scale));
  root.setAttribute("height", String(height * scale));
  const image = new Image();
  image.onload = () => {
    const canvas = document.createElement("canvas");
    canvas.width = width * scale;
    canvas.height = height * scale;
    canvas.getContext("2d")?.drawImage(image, 0, 0, canvas.width, canvas.height);
    save(canvas.toDataURL("image/png"), filename);
  };
  image.onerror = onError;
  image.src = svgUrl(new XMLSerializer().serializeToString(root));
}

function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <Button
      className="!px-2.5 !py-1 text-xs"
      onClick={async () => {
        await navigator.clipboard.writeText(text);
        setDone(true);
        setTimeout(() => setDone(false), 1500);
      }}
    >
      {done ? "Copied" : label}
    </Button>
  );
}

function Option({ option, filename }: { option: ContestOption; filename: string }) {
  const [failed, setFailed] = useState(false);
  return (
    <div className="rounded-[10px] border border-stone-200 p-3">
      <div className="text-sm font-medium text-stone-900">{option.name}</div>
      {option.idea && <p className="mt-0.5 text-xs text-stone-500">{option.idea}</p>}
      {option.svg && (
        <>
          {/* An SVG shown through <img> cannot run scripts or load anything. */}
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img src={svgUrl(option.svg)} alt={option.name} className="mt-2 max-h-80 w-full rounded-lg border border-stone-100 bg-stone-50 object-contain" />
          <div className="mt-2 flex flex-wrap gap-2">
            <Button className="!px-2.5 !py-1 text-xs" onClick={() => savePng(option.svg, `${filename}.png`, () => setFailed(true))}>
              Download PNG
            </Button>
            <Button className="!px-2.5 !py-1 text-xs" onClick={() => save(svgUrl(option.svg), `${filename}.svg`)}>
              Download SVG
            </Button>
          </div>
          {failed && <p className="mt-1 text-xs text-red-700">The PNG could not be made. Download the SVG instead.</p>}
        </>
      )}
      {option.text && (
        <>
          <div className="mt-2 whitespace-pre-wrap rounded-lg bg-stone-50 p-3 text-sm text-stone-800">{option.text}</div>
          <div className="mt-2">
            <CopyButton text={option.text} />
          </div>
        </>
      )}
    </div>
  );
}

function Bullets({ title, items }: { title: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <div>
      <div className="text-xs font-semibold text-stone-700">{title}</div>
      <ul className="mt-1 list-disc space-y-0.5 pl-5 text-sm text-stone-700">
        {items.map((item, i) => (
          <li key={i}>{item}</li>
        ))}
      </ul>
    </div>
  );
}

function ContestCard({ contest, onChanged }: { contest: Contest; onChanged: () => void }) {
  const [current, setCurrent] = useState(contest);
  const [open, setOpen] = useState(false);
  const [instructions, setInstructions] = useState("");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const draft = current.draft;

  async function run(name: string, path: string, method: string, body: unknown) {
    setBusy(name);
    setError("");
    try {
      setCurrent(await api<Contest>(path, { method, body }));
      onChanged();
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy("");
  }

  const mark = (status: string) => run(status, `/contests/${current.id}`, "PATCH", { status });

  return (
    <div className="rounded-[14px] border border-stone-200 bg-white p-4 shadow-card">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="text-left font-medium text-stone-900 hover:underline" onClick={() => setOpen(!open)}>
              {current.title}
            </button>
            <Badge tone={STATUS_TONE[current.status]}>{current.status}</Badge>
            {current.type === "guaranteed" && <Badge tone="green">guaranteed</Badge>}
            {current.ai_forbidden && <Badge tone="red">no AI allowed</Badge>}
            {current.upgrades.includes("sealed") && <Badge tone="gray">sealed</Badge>}
          </div>
          <div className="mt-0.5 text-xs text-stone-500">
            {current.entry_count} entries · {timeLeft(current.ends_at)} · posted {timeAgo(current.posted_at)}
          </div>
          <div className="mt-1 text-xs text-stone-500">{current.skills.slice(0, 6).join(" · ")}</div>
        </div>
        <div className="text-right">
          <div className="text-lg font-semibold text-stone-900">
            {current.prize} {current.currency}
          </div>
          {current.currency !== "USD" && <div className="text-xs text-stone-500">about {Math.round(current.prize_usd)} USD</div>}
        </div>
      </div>

      <div className="mt-3 flex flex-wrap gap-2">
        <Button className="!px-2.5 !py-1 text-xs" onClick={() => setOpen(!open)}>
          {open ? "Close" : draft ? "Open draft" : "Open"}
        </Button>
        {current.url && (
          <a href={current.url} target="_blank" rel="noopener noreferrer" className="self-center text-xs font-medium text-brand-700 hover:underline">
            View and submit on Freelancer
          </a>
        )}
      </div>

      {open && (
        <div className="mt-4 space-y-4 border-t border-stone-200 pt-4">
          <div className="max-h-72 overflow-y-auto whitespace-pre-wrap rounded-[10px] bg-stone-50 p-3 text-sm text-stone-800">{current.description}</div>
          <p className="text-xs text-stone-500">Files attached by the client are not read. Check the contest page for them.</p>
          {current.ai_forbidden && (
            <Notice tone="amber">This client does not allow AI-made work. You get a checklist and a plan only; make the entry yourself.</Notice>
          )}

          <div className="space-y-2">
            <Textarea
              rows={2}
              value={instructions}
              maxLength={2000}
              onChange={(e) => setInstructions(e.target.value)}
              placeholder="Optional: what to do differently, for example colours, style or tone"
            />
            <Button variant="primary" loading={busy === "draft"} disabled={!!busy} onClick={() => run("draft", `/contests/${current.id}/draft`, "POST", { instructions })}>
              {draft ? "New draft" : current.ai_forbidden ? "Make a plan" : "Create the work"}
            </Button>
            {busy === "draft" && <p className="text-xs text-stone-500">This can take a minute or two.</p>}
          </div>

          <Notice>{error}</Notice>

          {draft && (
            <div className="space-y-4">
              <p className="text-sm text-stone-800">{draft.summary}</p>
              {draft.warnings.length > 0 && (
                <Notice tone="amber">
                  {draft.warnings.map((w, i) => (
                    <span key={i} className="block">
                      {w}
                    </span>
                  ))}
                </Notice>
              )}
              {draft.options.length > 0 && (
                <div className={`grid gap-3 ${draft.deliverable === "vector" ? "md:grid-cols-2" : ""}`}>
                  {draft.options.map((option, i) => (
                    <Option key={`${current.drafted_at}:${i}`} option={option} filename={`contest-${current.id}-${i + 1}`} />
                  ))}
                </div>
              )}
              {draft.entry_description && (
                <div>
                  <div className="text-xs font-semibold text-stone-700">Entry title and description</div>
                  <div className="mt-1 whitespace-pre-wrap rounded-[10px] bg-stone-50 p-3 text-sm text-stone-800">
                    {draft.entry_title}
                    {"\n\n"}
                    {draft.entry_description}
                  </div>
                  <div className="mt-2 flex gap-2">
                    <CopyButton text={draft.entry_title} label="Copy title" />
                    <CopyButton text={draft.entry_description} label="Copy description" />
                  </div>
                </div>
              )}
              <Bullets title="Check before you submit" items={draft.requirements} />
              <Bullets title="Steps" items={draft.steps} />
            </div>
          )}

          <div className="flex flex-wrap gap-2 border-t border-stone-200 pt-3">
            {(current.status === "new" || current.status === "drafted") && (
              <>
                <Button disabled={!!busy} loading={busy === "submitted"} onClick={() => mark("submitted")}>
                  I submitted it
                </Button>
                <Button disabled={!!busy} loading={busy === "dismissed"} onClick={() => mark("dismissed")}>
                  Set aside
                </Button>
              </>
            )}
            {current.status === "submitted" && (
              <>
                <Button disabled={!!busy} loading={busy === "won"} onClick={() => mark("won")}>
                  Won
                </Button>
                <Button disabled={!!busy} loading={busy === "lost"} onClick={() => mark("lost")}>
                  Not won
                </Button>
              </>
            )}
            {!["new", "drafted"].includes(current.status) && (
              <Button disabled={!!busy} onClick={() => mark(draft ? "drafted" : "new")}>
                Back to open
              </Button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}

function SettingsCard({ initial, onSaved }: { initial: ContestSettings; onSaved: () => void }) {
  const [form, setForm] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit() {
    setBusy(true);
    setError("");
    try {
      await api<ContestSettings>("/contests/settings", { method: "PUT", body: form });
      onSaved();
    } catch (e) {
      setError((e as Error).message);
    }
    setBusy(false);
  }

  const check = (key: "auto_fetch" | "auto_draft" | "auto_draft_guaranteed_only" | "alerts" | "alert_guaranteed_only", label: string) => (
    <label className="flex items-center gap-2 text-sm text-stone-700">
      <input type="checkbox" checked={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.checked })} />
      {label}
    </label>
  );

  return (
    <Card title="Automatic contest tasks" className="mb-6">
      <div className="space-y-3">
        {check("auto_fetch", "Look for new contests by itself")}
        {check("auto_draft", "Automatically prepare drafts for open contests")}
        <p className="text-xs text-stone-500">Drafts are never submitted. The app prepares at most one per minute and up to your daily limit. Contests that forbid AI get a manual-work plan only.</p>
        {check("auto_draft_guaranteed_only", "Prepare guaranteed contests only")}
        {check("alerts", "Send a Telegram message for new contests")}
        {check("alert_guaranteed_only", "Alert for guaranteed contests only")}
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="Every (minutes)">
            <Input type="number" min={10} max={1440} value={form.interval_minutes} onChange={(e) => setForm({ ...form, interval_minutes: Number(e.target.value) })} />
          </Field>
          <Field label="Alert from prize (USD)">
            <Input type="number" min={0} value={form.alert_min_prize_usd} onChange={(e) => setForm({ ...form, alert_min_prize_usd: Number(e.target.value) })} />
          </Field>
          <Field label="Draft from prize (USD)">
            <Input type="number" min={0} value={form.auto_draft_min_prize_usd} onChange={(e) => setForm({ ...form, auto_draft_min_prize_usd: Number(e.target.value) })} />
          </Field>
          <Field label="Maximum drafts per day">
            <Input type="number" min={1} max={20} value={form.auto_drafts_per_day} onChange={(e) => setForm({ ...form, auto_drafts_per_day: Number(e.target.value) })} />
          </Field>
        </div>
        <Notice>{error}</Notice>
        <Button variant="primary" loading={busy} onClick={submit}>
          Save
        </Button>
      </div>
    </Card>
  );
}

export default function ContestsPage() {
  const [view, setView] = useState("open");
  const [category, setCategory] = useState("");
  const [sort, setSort] = useState("new");
  const [minPrize, setMinPrize] = useState("");
  const [guaranteed, setGuaranteed] = useState(false);
  const [mine, setMine] = useState(false);
  const [showSettings, setShowSettings] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<{ tone: "red" | "green"; text: string } | null>(null);
  const { data, error, loading, fetching, setPage, q, search, reload } = usePaged<Contest>("/contests", {
    filters: { view, category, sort, min_prize: String(Number(minPrize) || 0), guaranteed: String(guaranteed), mine: String(mine) },
  });
  const summary = useApi<ContestSummary>("/contests/summary", { keepPrevious: true });

  async function refresh() {
    setBusy(true);
    setMessage(null);
    try {
      const result = await api<{ fetched: number; new: number }>("/contests/refresh", { method: "POST" });
      setMessage({ tone: "green", text: `${result.fetched} open contests read, ${result.new} new.` });
      reload();
    } catch (e) {
      setMessage({ tone: "red", text: (e as Error).message });
    }
    summary.reload();
    setBusy(false);
  }

  return (
    <>
      <PageHeader
        title="Contests"
        subtitle="Find open contests and let the AI prepare the work. You check it and submit it on Freelancer yourself."
        action={
          <div className="flex gap-2">
            <Button onClick={() => setShowSettings(!showSettings)}>Settings</Button>
            <Button variant="primary" loading={busy} onClick={refresh}>
              Get new contests
            </Button>
          </div>
        }
      />
      <Notice tone={message?.tone ?? "red"}>{message?.text}</Notice>
      <Notice>{summary.data?.last_error}</Notice>

      {showSettings && summary.data && <SettingsCard initial={summary.data.settings} onSaved={() => { setShowSettings(false); summary.reload(); }} />}

      {summary.data && (
        <div className="mb-6 grid grid-cols-2 gap-3 lg:grid-cols-4">
          <Stat label="Open" value={summary.data.open} accent hint={`Read ${timeAgo(summary.data.last_fetched_at)}`} />
          <Stat label="Draft ready" value={summary.data.drafted} />
          <Stat label="Entered" value={summary.data.submitted} />
          <Stat label="Won" value={summary.data.won} hint={`about ${Math.round(summary.data.won_usd)} USD`} />
        </div>
      )}

      <div className="mb-3 flex flex-wrap gap-1.5">
        {VIEWS.map((v) => (
          <Button key={v.value} variant={view === v.value ? "primary" : undefined} className="!px-3 !py-1 text-xs" onClick={() => setView(v.value)}>
            {v.label}
          </Button>
        ))}
      </div>
      <div className="mb-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
        <SearchInput onSearch={search} placeholder="Search title or brief" />
        <Select aria-label="Category" value={category} onChange={(e) => setCategory(e.target.value)}>
          <option value="">All categories</option>
          {CATEGORIES.map((c) => (
            <option key={c} value={c}>
              {c}
            </option>
          ))}
        </Select>
        <Select aria-label="Sort" value={sort} onChange={(e) => setSort(e.target.value)}>
          <option value="new">Newest first</option>
          <option value="prize">Biggest prize</option>
          <option value="ending">Ending soon</option>
          <option value="entries">Fewest entries</option>
        </Select>
        <Input type="number" min={0} aria-label="Minimum prize in USD" placeholder="Minimum prize (USD)" value={minPrize} onChange={(e) => setMinPrize(e.target.value)} />
        <label className="flex items-center gap-2 text-sm text-stone-700">
          <input type="checkbox" checked={guaranteed} onChange={(e) => setGuaranteed(e.target.checked)} />
          Guaranteed only
        </label>
        <label className="flex items-center gap-2 text-sm text-stone-700">
          <input type="checkbox" checked={mine} onChange={(e) => setMine(e.target.checked)} />
          My skills only
        </label>
      </div>

      <Notice>{error}</Notice>
      <ListBody loading={loading} fetching={fetching}>
        {data?.total === 0 ? (
          <Empty>{emptyMessage(Boolean(q), view === "open" ? "No contests here. Press Get new contests, or loosen the filters." : "Nothing here yet.")}</Empty>
        ) : (
          <div className="space-y-3">
            {data?.items.map((c) => (
              <ContestCard key={c.id} contest={c} onChanged={summary.reload} />
            ))}
          </div>
        )}
      </ListBody>
      <Pagination data={data} fetching={fetching} onPage={setPage} />
    </>
  );
}
