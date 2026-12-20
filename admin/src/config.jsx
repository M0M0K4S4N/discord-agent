import { useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Feedback, editorClass, fieldClass, normalize, useUnsaved } from "./editor-shared";

const labels = { llm: "LLM", webui: "Web UI", catchup: "Catch-up" };
const sectionName = (key) => labels[key] || key[0].toUpperCase() + key.slice(1);
const fieldValue = (kind, value) => kind === "bool" ? Boolean(value) : kind === "list" ? (Array.isArray(value) ? value : []) : String(value ?? "");

export function Config({ request, active, raw }) {
  const [record, setRecord] = useState(null);
  const [fields, setFields] = useState(null);
  const [text, setText] = useState("");
  const [changes, setChanges] = useState({});
  const [version, setVersion] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const dirty = raw ? Boolean(record && text !== normalize(record.raw)) : Object.keys(changes).length > 0;
  useUnsaved(dirty || busy);

  function show(data) {
    setRecord(data); setText(normalize(data.raw)); setChanges({});
  }
  useEffect(() => {
    if (!active || record) return;
    const controller = new AbortController();
    const options = { signal: controller.signal };
    Promise.all([request("/api/config", options), raw ? null : request("/api/config/schema", options)]).then(([data, schema]) => {
      if (!controller.signal.aborted) { show(data); setFields(schema); setError(""); }
    }).catch((err) => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [active, raw, record, request, version]);

  function readDisk() {
    if (dirty && !window.confirm("Discard unsaved config changes?")) return;
    setRecord(null); setError(""); setNotice(""); setVersion((v) => v + 1);
  }

  function edit(name, value, initial) {
    setChanges((old) => {
      const next = { ...old };
      if (JSON.stringify(value) === JSON.stringify(initial)) delete next[name];
      else next[name] = value;
      return next;
    });
  }

  async function save(event) {
    event.preventDefault();
    if (!dirty || busy) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const values = {};
      if (!raw) for (const [section, key, kind] of fields.fields) {
        const name = `${section}.${key}`;
        if (!(name in changes)) continue;
        const value = changes[name];
        if ((kind === "int" || kind === "float") && value === "") continue;
        (values[section] ??= {})[key] = /^(int|float)/.test(kind) ? (value === "" ? null : Number(value)) : value;
      }
      if (raw || Object.keys(values).length) {
        await request(raw ? "/api/config" : "/api/config/form", { method: "POST", body: raw ? { raw: text, revision: record.revision } : { values } });
        setNotice("Saved. Use Reload bot to apply supported settings.");
      }
      show(await request("/api/config"));
    } catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  async function reload() {
    setBusy(true); setError(""); setNotice("");
    try { setNotice((await request("/api/reload", { method: "POST" })).summary); }
    catch (err) { setError(err.message); }
    finally { setBusy(false); }
  }

  const groups = new Map();
  for (const item of fields?.fields || []) {
    if (!groups.has(item[0])) groups.set(item[0], []);
    groups.get(item[0]).push(item);
  }
  return <>
    <header className="page-heading"><div><h1>{raw ? "Raw YAML" : "Config"}</h1><p>{raw ? "Edit the full YAML file. Changes are validated before writing." : "Edit common settings. Use Raw YAML for advanced settings."}</p></div>
      <Button variant="outline" onClick={reload} disabled={!record || dirty || busy}>Reload bot</Button>
    </header>
    <p className="mb-3 text-sm text-muted-foreground">Some settings, including Web UI settings, require a restart.</p>
    {record?.path && <p className="mb-4 font-mono text-xs break-all text-muted-foreground">{record.path}</p>}
    <Feedback error={error} notice={notice || (!record && !error ? "Loading configuration…" : "")} />
    <form className="grid gap-5" onSubmit={save}>
      {raw ? <Textarea aria-label="YAML source" className={`${editorClass} min-h-[28rem]`} spellCheck={false} autoComplete="off" value={record ? text : ""} disabled={!record || busy} onChange={(e) => setText(e.target.value)} /> :
        [...groups].map(([section, items], index) => <details key={section} open={index === 0 || undefined} className="rounded-lg border border-border bg-white">
          <summary className="p-3 text-sm font-semibold">{sectionName(section)}</summary>
          <fieldset disabled={busy || !record} className="grid min-w-0 gap-4 border-t border-border p-4 sm:grid-cols-2" aria-label={sectionName(section)}>
            {items.map(([, key, kind, label]) => {
              const name = `${section}.${key}`;
              const initial = fieldValue(kind, record?.values[section]?.[key]);
              const value = changes[name] ?? initial;
              const numeric = /^(int|float)/.test(kind);
              const caption = <span>{label}<small className="block font-mono font-normal break-all text-muted-foreground">{name}</small></span>;
              if (kind === "list") return <fieldset key={name} className="min-w-0 sm:col-span-2"><legend className="text-sm font-medium">{caption}</legend><div className="mt-2 flex flex-wrap gap-x-4 gap-y-2 text-sm">
                {fields.slash_commands.map((command) => <label key={command} className="flex items-center gap-1.5"><input type="checkbox" checked={value.includes(command)} onChange={(e) => edit(name, e.target.checked ? [...value, command] : value.filter((v) => v !== command), initial)} />/{command}</label>)}
              </div></fieldset>;
              if (kind === "bool") return <label key={name} className="flex min-w-0 items-center gap-3 text-sm"><input type="checkbox" name={name} checked={value} onChange={(e) => edit(name, e.target.checked, initial)} />{caption}</label>;
              return <label key={name} className={fieldClass}>{caption}<Input name={name} type={numeric ? "number" : "text"} step={!numeric ? undefined : kind.startsWith("int") ? 1 : "any"} value={value} onChange={(e) => edit(name, e.target.value, initial)} /></label>;
            })}
          </fieldset>
        </details>)}
      <div className="flex flex-wrap gap-2"><Button type="submit" disabled={!dirty || busy}>Save {raw ? "YAML" : "config"}</Button><Button type="button" variant="outline" disabled={busy} onClick={readDisk}>Read from disk</Button></div>
    </form>
  </>;
}
