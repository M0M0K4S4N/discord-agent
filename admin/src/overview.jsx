import { useEffect, useState } from "react";
import { ArrowUpRight, ChevronDown, RefreshCw } from "lucide-react";
import { Button } from "@/components/ui/button";

const runtime = [["Model", "model"], ["Uptime", "uptime"], ["Tools", "tools"], ["MCP servers", "mcp servers"]];
const usage = [["Messages", "messages"], ["LLM calls", "llm calls"], ["Input tokens", "tokens in"], ["Output tokens", "tokens out"]];
const system = [["LLM endpoint", "llm"], ["Web UI", "webui"], ["Replies", "replies"], ["Compactions", "compactions"], ["Compaction", "compaction"], ["History messages", "history messages"]];

function Rows({ items, data }) {
  return <dl className="divide-y divide-border">{items.map(([label, key]) => (
    <div key={key} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1fr)] gap-4 py-3 text-sm">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="text-right font-medium tabular-nums wrap-anywhere">{data[key] ?? "—"}</dd>
    </div>
  ))}</dl>;
}

export function Overview({ request, active }) {
  const [data, setData] = useState({});
  const [refresh, setRefresh] = useState(0);
  const [pending, setPending] = useState(true);
  const [error, setError] = useState("");
  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setPending(true);
    setError("");
    request("/api/status", { signal: controller.signal }).then(setData).catch((err) => {
      if (!controller.signal.aborted) setError(err.message);
    }).finally(() => { if (!controller.signal.aborted) setPending(false); });
    return () => controller.abort();
  }, [active, refresh, request]);
  const links = [
    ["Skills", "#skills", data["loaded skills"] != null && `${data["loaded skills"]} loaded`],
    ["Knowledge", "/#kb", data["knowledge docs"] != null && `${data["knowledge docs"]} ${data["knowledge docs"] === 1 ? "document" : "documents"}`],
    ["Identity & Memory", "/#editors"],
  ];
  return <>
    <header className="page-heading">
      <div><h1>Overview</h1><p>Runtime status and cumulative usage.</p></div>
      <Button variant="outline" onClick={() => setRefresh((n) => n + 1)} disabled={pending}><RefreshCw aria-hidden /> Refresh</Button>
    </header>
    {error && <p className="mb-5 text-sm text-destructive" role="alert">{error}</p>}
    <div className="grid gap-x-12 gap-y-8 sm:grid-cols-2" aria-busy={pending}>
      <section><h2 className="section-heading">Runtime</h2><Rows items={runtime} data={data} /></section>
      <section><h2 className="section-heading">Usage totals</h2><Rows items={usage} data={data} /></section>
      <section className="sm:col-span-2">
        <h2 className="section-heading">Manage</h2>
        <div className="divide-y divide-border">{links.map(([label, href, count]) => <a key={href} href={href} className="flex items-center justify-between gap-3 rounded-sm py-3 text-sm font-medium hover:text-primary hover:underline focus-visible:outline-ring">
          {label}<span className="flex items-center gap-3 text-xs text-muted-foreground">{count}<ArrowUpRight className="size-4" aria-hidden /></span>
        </a>)}</div>
      </section>
      <details className="group border-y border-border sm:col-span-2">
        <summary className="flex list-none items-center justify-between gap-3 py-3 text-sm font-medium focus-visible:outline-ring">System details<ChevronDown className="size-4 text-muted-foreground group-open:rotate-180" aria-hidden /></summary>
        <Rows items={system} data={data} />
      </details>
    </div>
  </>;
}
