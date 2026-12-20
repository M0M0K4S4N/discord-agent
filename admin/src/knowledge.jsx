import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Feedback, editorClass, fieldClass, normalize, selectClass, useUnsaved } from "./editor-shared";

const fields = [["title", "Title", 200], ["category", "Category", 120], ["tags", "Tags", 500]];
const keys = [...fields.map(([key]) => key), "content"];
const values = (doc) => Object.fromEntries(keys.map((key) => [key, doc?.[key] ?? ""]));
const emptyFilter = { q: "", category: "*", offset: 0 };

export function Knowledge({ request, active }) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState(emptyFilter);
  const [result, setResult] = useState(null);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState("");
  const [version, setVersion] = useState(0);
  const [selected, setSelected] = useState(null);
  const [draft, setDraft] = useState(() => values(null));
  const [files, setFiles] = useState([]);
  const [fileVersion, setFileVersion] = useState(0);
  const [uploadResult, setUploadResult] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const dirty = Boolean(selected && keys.some((key) => draft[key] !== normalize(selected[key])));
  useUnsaved(dirty || busy);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ q: filter.q, offset: filter.offset });
    if (filter.category !== "*") params.set("category", filter.category.slice(1));
    setLoading(true); setListError("");
    request(`/api/kb/manage?${params}`, { signal: controller.signal }).then((data) => {
      if (controller.signal.aborted) return;
      if ((filter.offset && filter.offset >= data.total) || (filter.category !== "*" && !data.categories.some(({ category }) => `:${category}` === filter.category))) {
        setFilter({ ...filter, category: data.categories.some(({ category }) => `:${category}` === filter.category) ? filter.category : "*", offset: 0 });
        return;
      }
      setResult(data);
    }).catch((err) => { if (!controller.signal.aborted) setListError(err.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [active, filter, request, version]);

  const refresh = () => setVersion((v) => v + 1);
  const mayDiscard = () => !dirty || window.confirm("Discard unsaved document changes?");
  function show(doc) {
    setSelected(doc); setDraft(Object.fromEntries(keys.map((key) => [key, normalize(doc[key])])));
  }
  async function run(action) {
    if (busy) return;
    setBusy(true); setError(""); setNotice("");
    try { await action(); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }
  function open(id) {
    if (!mayDiscard()) return;
    void run(async () => show(id == null ? {} : await request(`/api/kb/doc?id=${encodeURIComponent(id)}`)));
  }
  function save(event) {
    event.preventDefault();
    void run(async () => {
      const body = { id: selected.id ?? null, original: selected.id ? values(selected) : null, ...draft };
      show(await request("/api/kb/manage", { method: "PUT", body }));
      setNotice("Document saved."); refresh();
    });
  }
  function remove() {
    if (!window.confirm("Delete this document? Its source file in the import folder will also be removed.")) return;
    void run(async () => {
      const data = await request("/api/kb/delete", { method: "POST", body: { id: selected.id } });
      setSelected(null); setNotice(data.deleted ? "Document deleted." : "Document not found."); refresh();
    });
  }
  function upload(event) {
    event.preventDefault();
    if (!files.length) return;
    void run(async () => {
      const body = new FormData();
      files.forEach((file) => body.append("file", file));
      setUploadResult(null);
      const outcome = await request("/api/kb/upload", { method: "POST", body });
      setUploadResult(outcome); setFiles([]); setFileVersion((v) => v + 1);
      if (outcome.saved.length) refresh();
    });
  }

  return <>
    <header className="page-heading"><div><h1>Knowledge</h1><p>Search and manage documents Yume can reference.</p></div>
      <Button disabled={busy || !result || Boolean(listError)} onClick={() => open(null)}>New document</Button>
    </header>
    <Feedback error={error || listError} notice={notice} />
    <div className="grid items-start gap-6 lg:grid-cols-[minmax(230px,0.7fr)_minmax(0,1fr)]">
      <section className="min-w-0 space-y-3" aria-label="Documents" aria-busy={loading}>
        <form className="grid gap-2" onSubmit={(e) => { e.preventDefault(); setFilter({ ...filter, q: query.trim(), offset: 0 }); }}>
          <div className="flex gap-2"><Input className="min-w-0" aria-label="Search documents" placeholder="Search documents" value={query} onChange={(e) => setQuery(e.target.value)} /><Button variant="outline" type="submit">Search</Button></div>
          <select className={selectClass} aria-label="Filter by category" value={filter.category} onChange={(e) => setFilter({ ...filter, category: e.target.value, offset: 0 })}>
            <option value="*">All categories</option>
            {result?.categories.map(({ category, count }) => <option key={category} value={`:${category}`}>{category || "Uncategorized"} ({count})</option>)}
          </select>
        </form>
        {result?.docs.length > 0 && <ul className="max-h-72 divide-y divide-border overflow-auto rounded-lg border border-border bg-white lg:max-h-[30rem]">
          {result.docs.map((doc) => <li key={doc.id}><button type="button" className="block w-full px-3 py-2 text-left wrap-anywhere hover:bg-accent aria-pressed:bg-accent" disabled={busy} aria-pressed={selected?.id === doc.id} onClick={() => open(doc.id)}>
            <strong className="block text-sm font-medium">{doc.title}</strong><small className="text-muted-foreground">{doc.category || "Uncategorized"}{doc.tags ? ` · ${doc.tags}` : ""}</small>
          </button></li>)}
        </ul>}
        <p className="text-xs text-muted-foreground" role="status">{loading ? "Loading documents…" : result?.total ? `${filter.offset + 1}–${filter.offset + result.docs.length} of ${result.total}` : listError ? "" : "No matching documents"}</p>
        {result && <div className="flex gap-2">
          <Button variant="outline" size="sm" disabled={loading || !filter.offset} onClick={() => setFilter({ ...filter, offset: Math.max(0, filter.offset - result.limit) })}>Previous</Button>
          <Button variant="outline" size="sm" disabled={loading || filter.offset + result.docs.length >= result.total} onClick={() => setFilter({ ...filter, offset: filter.offset + result.limit })}>Next</Button>
        </div>}
        <details className="rounded-lg border border-border p-3"><summary className="text-sm font-medium">Upload files</summary>
          <form className="mt-3 grid gap-2" onSubmit={upload}>
            <label className={`${fieldClass} rounded-md border border-dashed border-input p-2`} onDragOver={(e) => e.preventDefault()} onDrop={(e) => { e.preventDefault(); if (!busy) setFiles(Array.from(e.dataTransfer.files)); }}>
              Markdown or text files (or drop here)
              <Input key={fileVersion} type="file" multiple accept=".md,.txt" disabled={busy} onChange={(e) => setFiles(Array.from(e.target.files))} />
            </label>
            {files.length > 0 && <p className="text-xs break-all">{files.map((file) => file.name).join(", ")}</p>}
            <div className="flex gap-2"><Button size="sm" type="submit" disabled={!result || busy || !files.length}>Upload</Button><Button size="sm" type="button" variant="ghost" disabled={busy || !files.length} onClick={() => { setFiles([]); setFileVersion((v) => v + 1); }}>Clear</Button></div>
          </form>
          {uploadResult && <p className="mt-2 text-xs whitespace-pre-wrap break-words" role="status">{uploadResult.saved.length} indexed, {uploadResult.errors.length} rejected{"\n"}{[...uploadResult.saved.map((doc) => doc.title), ...uploadResult.errors].join("\n")}</p>}
        </details>
      </section>
      {selected ? <form className="grid min-w-0 gap-3" onSubmit={save}>
        <div><h2 className="font-medium">{selected.id ? "Edit document" : "New document"}</h2><p className="text-xs break-all text-muted-foreground">{selected.source || "Managed in the knowledge database"}</p></div>
        <fieldset disabled={busy} className="grid min-w-0 gap-3">
          {fields.map(([key, label, limit]) => <label key={key} className={fieldClass}>{label}<Input maxLength={limit} required={key === "title"} value={draft[key]} list={key === "category" ? "knowledge-categories" : undefined} onChange={(e) => setDraft({ ...draft, [key]: e.target.value })} /></label>)}
          <datalist id="knowledge-categories">{result?.categories.filter(({ category }) => category).map(({ category }) => <option key={category} value={category} />)}</datalist>
          <label className={fieldClass}>Document content<Textarea className={editorClass} spellCheck={false} required value={draft.content} onChange={(e) => setDraft({ ...draft, content: e.target.value })} /></label>
          <div className="flex flex-wrap gap-2"><Button type="submit" disabled={!dirty}>Save document</Button><Button type="button" variant="outline" onClick={() => { if (mayDiscard()) setSelected(null); }}>Close</Button>
            {selected.id && <Button type="button" variant="ghost" className="text-destructive" onClick={remove}>Delete document</Button>}</div>
        </fieldset>
      </form> : <p className="text-sm text-muted-foreground">Select a document or create one.</p>}
    </div>
  </>;
}
