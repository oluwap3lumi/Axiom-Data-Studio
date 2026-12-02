"use client";

import { useCallback, useState } from "react";

import { EChart, type Tokens, axisCommon, tooltip } from "@/components/charts";
import { Button, ErrorNotice } from "@/components/ui";
import { type PowerRequest, type PowerResult, apiPost } from "@/lib/api/client";
import { formatNumber } from "@/lib/format";

const TESTS: { id: PowerRequest["test"]; label: string; effect: string }[] = [
  { id: "t_two_sample", label: "Two-sample t-test", effect: "Cohen's d" },
  { id: "t_one_sample", label: "One-sample t-test", effect: "Cohen's d" },
  { id: "t_paired", label: "Paired t-test", effect: "Cohen's d_z" },
  { id: "two_proportions", label: "Two proportions", effect: "Cohen's h (or give p1, p2)" },
  { id: "anova_oneway", label: "One-way ANOVA", effect: "Cohen's f" },
];

const inputCls = "h-8 w-full rounded border border-line-strong bg-surface px-2 text-[13px] text-ink";

function NumberField({ id, label, value, onChange, disabled, step = "any" }: { id: string; label: string; value: string; onChange: (v: string) => void; disabled?: boolean; step?: string }) {
  return (
    <div>
      <label htmlFor={id} className="mb-0.5 block text-[11px] font-semibold text-ink-2">
        {label}
      </label>
      <input id={id} type="number" step={step} className={inputCls} value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} />
    </div>
  );
}

export function PowerPanel() {
  const [test, setTest] = useState<PowerRequest["test"]>("t_two_sample");
  const [solve, setSolve] = useState<PowerRequest["solve_for"]>("n");
  const [effect, setEffect] = useState("0.5");
  const [n, setN] = useState("");
  const [power, setPower] = useState("0.8");
  const [alpha, setAlpha] = useState("0.05");
  const [k, setK] = useState("3");
  const [result, setResult] = useState<PowerResult | null>(null);
  const [error, setError] = useState<unknown>(null);

  const submit = async () => {
    const num = (v: string) => (v.trim() === "" ? null : Number(v));
    const body: Record<string, unknown> = {
      test,
      solve_for: solve,
      alpha: Number(alpha),
      effect_size: solve === "effect_size" ? null : num(effect),
      n: solve === "n" ? null : num(n),
      power: solve === "power" ? null : num(power),
      ...(test === "anova_oneway" ? { k_groups: Number(k) } : {}),
    };
    setError(null);
    try {
      setResult(await apiPost<PowerResult>("/power-analysis", body));
    } catch (e) {
      setResult(null);
      setError(e);
    }
  };

  const build = useCallback(
    (t: Tokens) => ({
      grid: { left: 56, right: 16, top: 16, bottom: 40 },
      tooltip: { ...tooltip(t), trigger: "axis" },
      xAxis: { type: "value", name: "n", nameLocation: "middle", nameGap: 26, ...axisCommon(t) },
      yAxis: { type: "value", min: 0, max: 1, name: "power", ...axisCommon(t) },
      series: [{ type: "line", showSymbol: false, data: (result?.curve ?? []).map((c) => [c.n, c.power]), lineStyle: { color: t.series, width: 2 } }],
    }),
    [result],
  );

  const effectLabel = TESTS.find((x) => x.id === test)?.effect ?? "effect size";
  return (
    <div className="space-y-3">
      <p className="text-[12px] text-ink-2">Plan a study: no data is used. Give two of sample size, power and effect size; the third is solved.</p>
      <div className="grid gap-3 sm:grid-cols-3">
        <div>
          <label htmlFor="pw-test" className="mb-0.5 block text-[11px] font-semibold text-ink-2">
            Test
          </label>
          <select id="pw-test" className={inputCls} value={test} onChange={(e) => setTest(e.target.value as PowerRequest["test"])}>
            {TESTS.map((x) => (
              <option key={x.id} value={x.id}>
                {x.label}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor="pw-solve" className="mb-0.5 block text-[11px] font-semibold text-ink-2">
            Solve for
          </label>
          <select id="pw-solve" className={inputCls} value={solve} onChange={(e) => setSolve(e.target.value as PowerRequest["solve_for"])}>
            <option value="n">sample size</option>
            <option value="power">power</option>
            <option value="effect_size">detectable effect</option>
          </select>
        </div>
        <NumberField id="pw-alpha" label="α (two-sided)" value={alpha} onChange={setAlpha} />
        <NumberField id="pw-effect" label={effectLabel} value={effect} onChange={setEffect} disabled={solve === "effect_size"} />
        <NumberField id="pw-n" label={test === "anova_oneway" ? "total n" : "n (group 1)"} value={n} onChange={setN} disabled={solve === "n"} step="1" />
        <NumberField id="pw-power" label="power" value={power} onChange={setPower} disabled={solve === "power"} />
        {test === "anova_oneway" && <NumberField id="pw-k" label="groups (k)" value={k} onChange={setK} step="1" />}
      </div>
      <Button variant="primary" onClick={submit}>
        Calculate
      </Button>
      {error !== null && <ErrorNotice error={error} />}
      {result && (
        <div className="space-y-2" aria-live="polite">
          <p className="text-[14px] font-semibold text-ink">
            {result.solved_for === "n" && `Required: ${result.n_required} ${result.n_meaning}${result.n_total && result.n_total !== result.n_required ? ` (total ${result.n_total})` : ""}`}
            {result.solved_for === "power" && `Power: ${formatNumber(result.value, 3)}`}
            {result.solved_for === "effect_size" && `Detectable effect: ${formatNumber(result.value, 3)} (${result.effect_definition})`}
          </p>
          <p className="text-[12px] text-ink-2">
            {result.method} · {result.library_version}
          </p>
          <ul className="list-disc pl-5 text-[12px] text-ink-2">
            {result.notes.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
          <EChart build={build} height={200} label="Power by sample size" />
        </div>
      )}
    </div>
  );
}
