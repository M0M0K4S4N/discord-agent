import { useEffect } from "react";

export const normalize = (text) => (text ?? "").replace(/\r\n?/g, "\n");
export const editorClass = "min-h-64 resize-y font-mono text-sm leading-relaxed";
export const fieldClass = "grid min-w-0 gap-1.5 text-sm font-medium";
export const selectClass = "h-9 min-w-0 rounded-md border border-input bg-background px-2 text-sm";

export function useUnsaved(dirty) {
  useEffect(() => {
    if (!dirty) return;
    function warn(event) { event.preventDefault(); event.returnValue = ""; }
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
}

export function Feedback({ error, notice }) {
  return <>
    {error && <p className="my-3 text-sm break-words text-destructive" role="alert">{error}</p>}
    {notice && <p className="my-3 whitespace-pre-wrap text-sm break-words text-primary" role="status">{notice}</p>}
  </>;
}
