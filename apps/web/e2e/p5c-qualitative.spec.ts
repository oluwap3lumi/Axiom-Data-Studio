import { type APIRequestContext, expect, test } from "@playwright/test";

const H = { origin: "http://127.0.0.1:3012", "x-axiom-csrf": "1" };
const ANSWERS = "rid,region,answer\n1,north,Lovely staff 😀 but the wait was long\n2,south,Fair price and no wait\n3,north,All good\n9,south,Too long a wait\n";
const SURVEY = "id,score\n1,3\n2,9\n3,8\n4,7\n";

async function api<T>(req: APIRequestContext, path: string, body: unknown): Promise<T> {
  const res = await req.post(`/api/axiom${path}`, { data: body, headers: H });
  expect(res.ok(), await res.text()).toBeTruthy();
  return (await res.json()) as T;
}

async function importCsv(req: APIRequestContext, pid: string, name: string, csv: string) {
  const up = await req.post(`/api/axiom/projects/${pid}/uploads`, { data: Buffer.from(csv, "utf-8"), headers: { ...H, "content-type": "application/octet-stream", "x-axiom-filename": `${name}.csv` } });
  const upload = (await up.json()) as { id: string; inspection: { dialect: unknown; columns: { index: number; suggested_name: string; suggested_type: string }[] } };
  const columns = upload.inspection.columns.map((c) => ({ source_index: c.index, name: c.suggested_name, logical_type: c.suggested_type }));
  const job = await api<{ id: string }>(req, `/projects/${pid}/datasets/import`, { upload_id: upload.id, dataset_name: name, options: { format: "csv", dialect: upload.inspection.dialect, columns } });
  await expect.poll(async () => ((await (await req.get(`/api/axiom/jobs/${job.id}`)).json()) as { state: string }).state, { timeout: 30_000 }).toBe("succeeded");
}

test("qualitative: import answers → codebook revisions → exact coding → review suggestions → analysis → join", async ({ page }) => {
  test.setTimeout(240_000);
  const req = page.request;
  await expect.poll(async () => (await req.get("/api/axiom/health")).status(), { timeout: 60_000 }).toBe(200);
  const project = await api<{ id: string }>(req, "/projects", { name: `E2E qual ${Date.now()}` });
  await importCsv(req, project.id, "answers", ANSWERS);
  await importCsv(req, project.id, "survey", SURVEY);

  await page.goto(`/projects/${project.id}/qualitative`);
  await expect(page.getByRole("heading", { name: "Qualitative analysis", level: 1 })).toBeVisible({ timeout: 60_000 });
  await page.getByLabel("Document source").selectOption("dataset");
  await page.getByLabel("Source dataset").selectOption({ label: "answers" });
  await page.getByLabel("Text column").selectOption("answer");
  await page.getByLabel("Respondent id column").selectOption("rid");
  await page.getByRole("checkbox", { name: "region" }).check();
  await page.getByRole("button", { name: "Add documents" }).click();
  await expect(page.getByText("4 documents created")).toBeVisible();

  // Codebook: every save is a new revision.
  await page.getByRole("tab", { name: "Codebook" }).click();
  await page.getByLabel("Codebook name").fill("Themes");
  await page.getByRole("button", { name: "Create" }).click();
  await page.getByLabel("New code name").fill("Waiting");
  await page.getByRole("button", { name: "Add code" }).click();
  await page.getByLabel("New code name").fill("Price");
  await page.getByRole("button", { name: "Add code" }).click();
  await page.getByLabel("Keywords of Waiting").fill("wait");
  await page.getByRole("button", { name: "Save as revision 2" }).click();
  await expect(page.getByRole("list", { name: "Revisions" })).toContainText("added 'Waiting'; added 'Price'");

  // Select text after an emoji with the mouse: the stored evidence must be exact.
  await page.getByRole("tab", { name: "Documents and coding" }).click();
  const body = page.getByRole("document", { name: "Document text" });
  await expect(body).toHaveText("Lovely staff 😀 but the wait was long");
  await body.getByText("Lovely staff").dblclick({ position: { x: 8, y: 12 } });
  await expect(page.getByLabel("Selected evidence")).toContainText("Lovely");
  await page.getByLabel("Exact passage").fill("the wait was long");
  await page.getByRole("button", { name: "Find" }).click();
  await expect(page.getByLabel("Selected evidence")).toContainText("characters 19–36");
  await page.getByLabel("Code", { exact: true }).selectOption({ label: "Waiting" });
  await page.getByRole("button", { name: "Apply code" }).click();
  const evidence = page.getByRole("list", { name: "Evidence" });
  await expect(evidence).toContainText("“the wait was long”");
  await expect(body.locator("mark")).toHaveText("the wait was long");

  // Suggestions are opt-in and do not count until approved.
  await page.getByRole("list", { name: "Documents" }).getByRole("button", { name: /answers · 2/ }).click();
  await expect(page.getByRole("button", { name: "Suggest codes" })).toBeDisabled();
  await page.getByRole("checkbox", { name: /Allow machine suggestions/ }).check();
  await page.getByRole("button", { name: "Suggest codes" }).click();
  await expect(page.getByText(/1 suggestion to review/)).toBeVisible();
  await page.getByRole("tab", { name: "Analysis" }).click();
  await expect(page.getByText("Not counted: 1 unreviewed machine suggestion(s).")).toBeVisible();
  await expect(page.getByText(/Based on 1 approved passages in 4 documents/)).toBeVisible();
  await page.getByRole("tab", { name: "Documents and coding" }).click();
  await page.getByRole("list", { name: "Documents" }).getByRole("button", { name: /answers · 2/ }).click();
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(evidence).toContainText("approved");

  await page.getByRole("tab", { name: "Analysis" }).click();
  await expect(page.getByText(/Based on 2 approved passages in 4 documents/)).toBeVisible();
  await page.getByLabel("Attribute", { exact: true }).selectOption("region");
  await expect(page.getByRole("table", { name: "Codes by attribute" }).getByRole("row", { name: /Waiting/ })).toContainText("1 (50%)");
  const href = await page.getByRole("link", { name: "Approved evidence CSV" }).getAttribute("href");
  const csv = await (await req.get(href ?? "")).text();
  expect(csv).toContain("the wait was long");

  // Join to the survey: respondent 9 has no survey row, survey row 4 has no document.
  await page.getByLabel("Structured dataset").selectOption({ label: "survey" });
  await page.getByLabel("Join key column").selectOption("id");
  await page.getByRole("button", { name: "Join", exact: true }).click();
  const report = page.getByRole("status", { name: "Join report" });
  await expect(report).toContainText("3 of 4 documents matched; 1 of 4 dataset rows have no document");
  await expect(report).toContainText("Documents without a dataset row: 9");
  await report.getByRole("link", { name: "Open the joined dataset" }).click();
  await expect(page.getByText("code_waiting").first()).toBeVisible({ timeout: 60_000 });
});
