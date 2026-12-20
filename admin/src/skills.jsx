import { useCallback, useEffect, useState } from "react";
import { FileText, Plus, RefreshCw, Search } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from "@/components/ui/alert-dialog";

const BASE = "/api/skills";
const STARTER = "---\nname: my-skill\ndescription: Describe when to use this skill.\n---\n\n# Instructions\n";
const normalize = (text) => text.replace(/\r\n?/g, "\n");

export function Skills({ request, active }) {
  const [rows, setRows] = useState([]);
  const [filter, setFilter] = useState("");
  const [selected, setSelected] = useState(null);
  const [text, setText] = useState("");
  const [folder, setFolder] = useState("");
  const [reading, setReading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [listError, setListError] = useState("");
  const [notice, setNotice] = useState("");
  const [discard, setDiscard] = useState(null);
  const [version, setVersion] = useState(0);
  const dirty = selected && (text !== normalize(selected.content) || (!selected.id && folder !== ""));
  const refresh = useCallback(() => setVersion((n) => n + 1), []);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    setReading(true);
    setListError("");
    request(BASE, { signal: controller.signal }).then(({ skills }) => { if (!controller.signal.aborted) setRows(skills); })
      .catch((err) => { if (!controller.signal.aborted) setListError(err.message); })
      .finally(() => { if (!controller.signal.aborted) setReading(false); });
    return () => controller.abort();
  }, [active, request, version]);

  useEffect(() => {
    if (!dirty && !busy) return;
    const warn = (e) => { e.preventDefault(); e.returnValue = ""; };
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty, busy]);

  function show(skill) {
    setSelected(skill);
    setText(normalize(skill.content));
    setFolder("");
  }

  async function open(id) {
    setError("");
    setNotice("");
    if (!id) { show({ id: null, content: STARTER }); return; }
    setBusy(true);
    try { show(await request(`${BASE}/${encodeURIComponent(id)}`)); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  function choose(id) {
    if (busy || (selected && selected.id === id)) return;
    if (dirty) setDiscard({ id });
    else void open(id);
  }

  async function save(change) {
    if (!selected || busy) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const body = selected.id ? { revision: selected.revision, ...change } : { folder: folder.trim(), content: text };
      const path = selected.id ? `${BASE}/${encodeURIComponent(selected.id)}` : BASE;
      const saved = await request(path, { method: selected.id ? "PUT" : "POST", body });
      show(saved);
      setNotice("enabled" in change ? (saved.enabled ? "Skill enabled." : "Skill disabled.") : "Skill saved.");
      refresh();
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  const query = filter.trim().toLocaleLowerCase();
  const matches = rows.filter((row) => `${row.name} ${row.description}`.toLocaleLowerCase().includes(query));
  return <>
    <header className="page-heading"><div><h1>Skills</h1><p>Manage Markdown instructions available to Yume.</p></div>
      <Button onClick={() => choose(null)} disabled={busy || reading || Boolean(listError)}><Plus aria-hidden /> New skill</Button>
    </header>
    {listError && <p className="mb-4 text-sm text-destructive" role="alert">{listError}</p>}
    <div className="grid items-start gap-6 lg:grid-cols-[minmax(225px,0.43fr)_minmax(0,1fr)]">
      <section className="min-w-0 overflow-hidden rounded-lg border border-border bg-white" aria-label="Skill list" aria-busy={reading}>
        <div className="flex gap-2 border-b border-border p-3">
          <div className="relative min-w-0 flex-1"><Search className="pointer-events-none absolute top-2.5 left-2.5 size-4 text-muted-foreground" aria-hidden />
            <Input aria-label="Search skills" placeholder="Search skills" className="pl-8" value={filter} onChange={(e) => setFilter(e.target.value)} />
          </div>
          <Button variant="ghost" size="icon" aria-label="Refresh skills" onClick={refresh} disabled={reading || busy}><RefreshCw aria-hidden /></Button>
        </div>
        <ul className="max-h-60 divide-y divide-border overflow-y-auto lg:max-h-[34rem]">
          {matches.map((row) => <li key={row.id}>
            <button type="button" aria-pressed={selected?.id === row.id} disabled={busy || Boolean(listError)} onClick={() => choose(row.id)} className="block w-full min-w-0 px-4 py-3 text-left hover:bg-accent/60 focus-visible:outline-ring aria-pressed:bg-accent">
              <span className="flex items-start justify-between gap-2"><strong className="text-sm font-medium wrap-anywhere">{row.name}</strong>{!row.enabled && <span className="text-xs text-muted-foreground">Disabled</span>}</span>
              {row.description && <span className="mt-0.5 line-clamp-2 text-xs text-muted-foreground wrap-anywhere">{row.description}</span>}
            </button>
          </li>)}
        </ul>
        {!matches.length && !listError && <p className="px-4 py-5 text-sm text-muted-foreground">{reading ? "Loading skills…" : query ? "No matching skills." : "No skills installed."}</p>}
      </section>
      <section className="min-w-0 overflow-hidden rounded-lg border border-border bg-white" aria-label="Skill editor">
        {(error || notice) && <p className={`px-4 pt-3 text-sm ${error ? "text-destructive" : "text-primary"}`} role={error ? "alert" : "status"}>{error || notice}</p>}
        {selected ? <form onSubmit={(e) => { e.preventDefault(); void save({ content: text }); }}>
          <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-4 py-3">
            <div className="min-w-0"><h2 className="text-sm font-semibold wrap-anywhere">{selected.id ? selected.name : "New skill"}</h2>
              <p className="mt-0.5 font-mono text-xs text-muted-foreground">SKILL.md</p></div>
            {selected.id && <span className="rounded-md bg-muted px-2 py-1 text-xs text-muted-foreground">{selected.enabled ? "Enabled" : "Disabled"}</span>}
          </div>
          {!selected.id && <div className="grid gap-1.5 px-4 pt-4"><label htmlFor="skill-folder" className="text-sm font-medium">Folder name</label>
            <Input id="skill-folder" value={folder} onChange={(e) => setFolder(e.target.value)} placeholder="my-skill" maxLength={64} required disabled={busy} />
          </div>}
          <div className="p-4"><Textarea id="skill-content" aria-label="Skill Markdown" className="min-h-72 resize-y bg-[#f8f9f6] font-mono text-sm" spellCheck={false} value={text} onChange={(e) => setText(e.target.value)} required disabled={busy} /></div>
          <div className="flex flex-wrap items-center gap-2 border-t border-border px-4 py-3">
            <Button type="submit" disabled={busy || (selected.id ? !dirty : !folder.trim())}>Save skill</Button>
            {selected.id && <>
              <Button type="button" variant="outline" disabled={busy || dirty} onClick={() => save({ enabled: !selected.enabled })}>{selected.enabled ? "Disable" : "Enable"}</Button>
              <Button type="button" variant="ghost" disabled={busy} onClick={() => dirty ? setDiscard({ id: selected.id }) : open(selected.id)}>Reload file</Button>
            </>}
            {dirty && <span className="text-xs text-muted-foreground">Unsaved changes</span>}
          </div>
        </form> : <div className="grid min-h-72 place-content-center gap-2 p-5 text-center text-sm text-muted-foreground">
          <FileText className="mx-auto size-5" aria-hidden />{busy ? "Opening skill…" : "Select a skill to edit its instructions."}
        </div>}
      </section>
    </div>
    <AlertDialog open={Boolean(discard)} onOpenChange={(open) => { if (!open) setDiscard(null); }}>
      <AlertDialogContent><AlertDialogHeader><AlertDialogTitle>Discard unsaved changes?</AlertDialogTitle>
        <AlertDialogDescription>Changes to this skill have not been saved.</AlertDialogDescription></AlertDialogHeader>
        <AlertDialogFooter><AlertDialogCancel>Keep editing</AlertDialogCancel><AlertDialogAction onClick={() => { if (discard) void open(discard.id); }}>Discard</AlertDialogAction></AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </>;
}
