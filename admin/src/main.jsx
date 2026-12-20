import React, { useCallback, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { ArrowUpRight, AudioLines, BookOpen, CodeXml, Fingerprint, KeyRound, LayoutGrid, Settings2, Terminal, Workflow } from "lucide-react";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import { api } from "./api";
import { Overview } from "./overview";
import { Knowledge } from "./knowledge";
import { Identity } from "./identity";
import { Config } from "./config";
import { Skills } from "./skills";
import "./styles.css";

const KEY = "webui_token";
const readToken = () => { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } };
const navigation = [
  ["Overview", "#overview", LayoutGrid], ["Skills", "#skills", Workflow],
  ["Knowledge", "#kb", BookOpen], ["Identity & Memory", "#editors", Fingerprint],
  ["Config", "#form", Settings2], ["Raw YAML", "#raw", CodeXml], ["Agent dashboard", "/dash", Terminal],
];
const currentView = () => navigation.some(([, href]) => href.startsWith("#") && href === location.hash)
  ? location.hash.slice(1) : "overview";

function TokenForm({ onSubmit, onClose }) {
  const [value, setValue] = useState("");
  return <form className="mb-6 grid gap-3 rounded-lg border border-border bg-white p-4" onSubmit={(e) => { e.preventDefault(); if (value.trim()) onSubmit(value.trim()); }}>
    <label className="text-sm font-medium" htmlFor="webui-token">WebUI access token</label>
    <div className="flex flex-wrap gap-2">
      <Input id="webui-token" className="min-w-40 flex-1" type="password" autoComplete="off" value={value} onChange={(e) => setValue(e.target.value)} required />
      <Button type="submit">Connect</Button><Button type="button" variant="ghost" onClick={onClose}>Close</Button>
    </div>
  </form>;
}

function App() {
  const [view, setView] = useState(currentView);
  const [token, setToken] = useState(readToken);
  const [attempt, setAttempt] = useState(0);
  const [tokenForm, setTokenForm] = useState(false);
  useEffect(() => {
    const onHashChange = () => setView(currentView());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);
  const request = useCallback(async (path, options) => {
    try { return await api(path, token, options); }
    catch (error) {
      if (error.status === 401 && !options?.signal?.aborted) setTokenForm(true);
      throw error;
    }
  }, [token, attempt]);
  function connect(value) {
    try { localStorage.setItem(KEY, value); } catch { /* session only */ }
    setToken(value);
    setAttempt((n) => n + 1);
    setTokenForm(false);
  }
  return <div className="min-h-dvh lg:grid lg:grid-cols-[224px_minmax(0,1fr)]">
    <aside className="border-b border-border bg-[#f1f3ee] px-4 py-4 lg:sticky lg:top-0 lg:h-dvh lg:border-r lg:border-b-0 lg:px-4 lg:py-7" aria-label="Admin navigation">
      <a href="#overview" className="mb-4 flex items-center gap-3 rounded-md px-2 focus-visible:outline-ring lg:mb-8">
        <span className="grid size-9 place-items-center rounded-lg bg-primary text-white"><AudioLines className="size-5" aria-hidden /></span>
        <span className="grid leading-tight"><strong className="text-sm">Yume</strong><span className="text-xs text-muted-foreground">Admin console</span></span>
      </a>
      <nav aria-label="Workspace" className="flex flex-wrap gap-1 lg:flex-col">
        {navigation.map(([label, href, Icon], index) => {
          const active = href === `#${view}`;
          return <a key={href} href={href} aria-current={active ? "page" : undefined} className={`flex min-h-9 items-center gap-2 rounded-md px-2 text-xs font-medium focus-visible:outline-ring lg:px-3 lg:text-sm ${active ? "bg-[#dfe8dd] text-primary" : "text-muted-foreground hover:bg-accent hover:text-foreground"} ${index === 2 ? "lg:mt-4" : ""}`}>
            <Icon className="size-4 shrink-0" aria-hidden />{label}{index === 6 && <ArrowUpRight className="ml-auto size-3" aria-hidden />}
          </a>;
        })}
      </nav>
      <button type="button" className="mt-3 flex items-center gap-2 rounded-md px-2 py-1 text-xs text-muted-foreground hover:text-foreground focus-visible:outline-ring lg:mt-7 lg:px-3" onClick={() => setTokenForm((open) => !open)}><KeyRound className="size-4" aria-hidden /> Access token</button>
    </aside>
    <main className="mx-auto w-full max-w-6xl min-w-0 px-4 py-7 sm:px-8 lg:px-12 lg:py-12">
      {tokenForm && <TokenForm onSubmit={connect} onClose={() => setTokenForm(false)} />}
      <div hidden={view !== "overview"}><Overview request={request} active={view === "overview"} /></div>
      <div hidden={view !== "skills"}><Skills request={request} active={view === "skills"} /></div>
      <div hidden={view !== "kb"}><Knowledge request={request} active={view === "kb"} /></div>
      <div hidden={view !== "editors"}><Identity request={request} active={view === "editors"} /></div>
      <div hidden={view !== "form"}><Config request={request} active={view === "form"} /></div>
      <div hidden={view !== "raw"}><Config request={request} active={view === "raw"} raw /></div>
    </main>
  </div>;
}

createRoot(document.getElementById("root")).render(<App />);
