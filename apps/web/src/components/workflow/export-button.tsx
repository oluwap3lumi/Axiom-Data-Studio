"use client";

// Download a runnable export bundle (script, notebook, SQL, capability map) for a saved
// revision. Data is excluded unless the user opts in for this download.
import { useState } from "react";

import { Button } from "@/components/ui";

export function ExportBundleButton({ revisionId }: { revisionId: string | null }) {
  const [includeData, setIncludeData] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const download = async () => {
    if (!revisionId) return;
    setBusy(true);
    setError("");
    try {
      const res = await fetch(`/api/axiom/workflow-revisions/${revisionId}/exports`, {
        method: "POST",
        headers: { "content-type": "application/json", "x-axiom-csrf": "1" },
        body: JSON.stringify({ include_data: includeData }),
      });
      if (!res.ok) {
        const body = (await res.json().catch(() => ({}))) as { message?: string };
        throw new Error(body.message ?? `Export failed (${res.status})`);
      }
      const name = /filename="([^"]+)"/.exec(res.headers.get("content-disposition") ?? "")?.[1] ?? "axiom-workflow.zip";
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement("a");
      a.href = url;
      a.download = name;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Export failed");
    } finally {
      setBusy(false);
    }
  };
  return (
    <span className="flex items-center gap-2">
      <label className="flex items-center gap-1 text-[12px] text-ink-2" title="Copies the input snapshots into the bundle">
        <input type="checkbox" checked={includeData} onChange={(e) => setIncludeData(e.target.checked)} />
        Include data
      </label>
      <Button onClick={() => void download()} disabled={!revisionId || busy} title={revisionId ? "Python script, notebook, SQL and capability map for the saved revision" : "Save a revision first"}>
        {busy ? "Exporting…" : "Export code"}
      </Button>
      {error && (
        <span role="alert" className="text-[12px] text-danger">
          {error}
        </span>
      )}
    </span>
  );
}
