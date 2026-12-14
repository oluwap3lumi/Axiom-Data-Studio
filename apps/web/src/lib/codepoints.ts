// Evidence offsets are Unicode code points into the stored text (the API's contract), while
// JavaScript strings and DOM selections count UTF-16 units: characters such as emoji take two.

/** UTF-16 index → code-point index. */
export function toCodePoints(text: string, utf16: number): number {
  let n = 0;
  for (let i = 0; i < utf16 && i < text.length; n++) i += (text.codePointAt(i) ?? 0) > 0xffff ? 2 : 1;
  return n;
}

export type Span = { id: string; start: number; end: number };
export type Segment = { text: string; spans: string[] };

/** Split text at span boundaries (offsets in code points); overlapping spans share segments.
 * Joining every segment's text reproduces the input exactly. */
export function segments(text: string, spans: Span[]): Segment[] {
  const cuts = [...new Set(spans.flatMap((s) => [s.start, s.end]))].sort((a, b) => a - b);
  const out: Segment[] = [];
  let from = 0; // UTF-16
  let cp = 0; // code points
  let cpFrom = 0;
  const push = (to: number) => {
    if (to > from) out.push({ text: text.slice(from, to), spans: spans.filter((s) => s.start <= cpFrom && s.end > cpFrom).map((s) => s.id) });
    from = to;
    cpFrom = cp;
  };
  let i = 0;
  for (const cut of cuts) {
    while (cp < cut && i < text.length) {
      i += (text.codePointAt(i) ?? 0) > 0xffff ? 2 : 1;
      cp++;
    }
    push(i);
  }
  cp = Number.POSITIVE_INFINITY;
  push(text.length);
  return out;
}
