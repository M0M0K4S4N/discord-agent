import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Feedback, editorClass, normalize, useUnsaved } from "./editor-shared";

const files = {
  system: ["System prompt", "Replaces the default system prompt. Clear to use the configured default."],
  soul: ["Persona", "Adds persona and writing style. Clear to remove this section."],
  memory: ["Shared memory", "Shared across conversations when memory is enabled. Prompt limits still apply."],
};

export function Identity({ request, active }) {
  const [kind, setKind] = useState("system");
  const [record, setRecord] = useState(null);
  const [text, setText] = useState("");
  const [version, setVersion] = useState(0);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const dirty = Boolean(record && text !== normalize(record.content));
  const path = `/api/editor/${kind}`;
  useUnsaved(dirty || saving);

  useEffect(() => {
    if (!active || record) return;
    const controller = new AbortController();
    request(path, { signal: controller.signal }).then((data) => {
      if (!controller.signal.aborted) { setRecord(data); setText(normalize(data.content)); setError(""); }
    }).catch((err) => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [active, path, record, request, version]);

  function open(next) {
    if (dirty && !window.confirm("Discard unsaved file changes?")) return;
    setRecord(null); setKind(next); setVersion((n) => n + 1); setError(""); setNotice("");
  }

  async function save(event) {
    event.preventDefault();
    if (!dirty || saving) return;
    setSaving(true); setError(""); setNotice("");
    try {
      const saved = await request(path, { method: "PUT", body: { content: text, revision: record.revision } });
      setRecord(saved); setText(normalize(saved.content)); setNotice("Saved. Applies on the next bot prompt.");
    } catch (err) { setError(err.message); }
    finally { setSaving(false); }
  }

  return <>
    <header className="page-heading"><div><h1>Identity &amp; Memory</h1><p>Edit Yume’s instructions, persona and shared memory.</p></div></header>
    <div className="mb-5 flex flex-wrap gap-2" aria-label="Identity files">
      {Object.entries(files).map(([key, [label]]) => <Button key={key} variant={kind === key ? "secondary" : "outline"} aria-pressed={kind === key} disabled={saving} onClick={() => { if (key !== kind) open(key); }}>{label}</Button>)}
    </div>
    <form className="grid gap-3" onSubmit={save}>
      <div><label className="font-medium break-all" htmlFor="identity-content">{record?.filename || files[kind][0]}</label><p className="mt-1 text-sm text-muted-foreground">{files[kind][1]}</p></div>
      <Textarea id="identity-content" className={editorClass} value={record ? text : ""} disabled={!record || saving} spellCheck={false} onChange={(e) => setText(e.target.value)} />
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={!dirty || saving}>Save file</Button><Button type="button" variant="outline" disabled={saving} onClick={() => open(kind)}>Reload file</Button></div>
    </form>
    <Feedback error={error} notice={notice || (!record && !error ? "Loading file…" : "")} />
  </>;
}
