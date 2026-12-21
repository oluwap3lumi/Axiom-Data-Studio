# Walkthroughs

Four short tours, to be done in order. Together they take you from a raw file to a report. They use synthetic data: 1,000 made-up orders. An automated test performs the same steps and checks the numbers shown here.

**Get the demo file.** In a release, it is `examples/orders_1000.csv` in the program folder. In a source checkout, run `corepack pnpm demo:seed`, which writes `examples/data/orders_1000.csv`.

## 1. From a file to checked data

1. On **Projects**, enter a name and choose **Create project**. Open the project.
2. Choose **Import data** and select `orders_1000.csv`. Axiom proposes a type for each column. Nothing is imported until you confirm.
3. Change the type of `amount` to **decimal**. Decimals are exact, which is what you want for money. Then choose **Import and create snapshot**. The profile opens when the import finishes.
4. Select the **amount** column. The mean is 833.85 and the median (shown as "Quantile p50") is 660.81, so a few large orders pull the average up.
5. Open the **Quality** tab. Set the rule kind to unique, tick `order_id`, choose **Add rule**, then **Run checks**. The rule passes: no order appears twice.

![Profile of the amount column](images/profile.png)

The original file and the snapshot are never changed. Importing again creates a new version.

## 2. Compare two groups

Question: do returned orders differ in value from the others?

1. Open **Statistics**. Set the goal to compare groups, the outcome to `amount` and the groups to `is_returned`.
2. Choose **Recommend methods**. Axiom suggests Welch's t-test and gives its reasons.
3. Choose **Review Welch's t-test**. Read the assumptions, then choose **Run analysis**.

The result is p = 0.514. The 39 returned orders average 912.81 and the other 961 average 830.64, but a gap this size is common by chance with so few returns. This does **not** show that the groups are equal; the confidence interval (−334.6 to 170.2) shows which differences remain plausible.

Axiom also marks the result **assumption warning**: order values are skewed, not normally distributed. It suggests a rank-based test or a bootstrap interval as a cross-check.

![Result of the comparison](images/statistical-lab.png)

## 3. Build a repeatable workflow

1. Open **Workflows**, enter a name, choose **Create workflow** and open it.
2. Add **Dataset**, **Filter rows** and **Group & aggregate** from the list on the left. Select your dataset in the first step.
3. Connect them. Select **Filter rows** and set its input to `source_1.table`, then select **Group & aggregate** and set its input to `filter_1.table`. You can also drag from the right edge of one step to the left edge of the next.
4. In **Filter rows**, keep rows where `is_returned` equals `false`.
5. In **Group & aggregate**, tick `region` and add an aggregation: the sum of `amount`, named `sales`.
6. When the editor shows **valid**, choose **Run**. Then select `aggregate_1` in the run table to see its output.

| Region | Sales |
|---|---:|
| Central | 170,677.82 |
| East | 130,631.58 |
| North | 158,889.42 |
| South | 165,739.96 |
| West | 172,310.45 |

![Workflow and its output](images/workflow.png)

**Export code** downloads the same workflow as a Python script, a notebook and SQL. Your data is not included unless you ask for it.

## 4. Plan a budget and report it

1. Open **Decision Lab**. The example has two activities, ads and events, that share a budget of 20.
2. Enter a model name, choose **Preview model** to read it in words, then **Create** and **Run**. The best value is 30: spend the whole budget on ads.
3. Open **Reports** and enter a title. Under the results, pick the decision run and choose **Add result**, then **Create report**.
4. Choose **Render now**, then **Verify**. Axiom re-opens the stored result and checks that every number in the report still matches it.

![Verified report](images/report.png)

## Where to go next

- Predictive models: [predictive.md](methods/predictive.md)
- Cause and effect: [causal.md](methods/causal.md)
- Interviews and open answers: [qualitative.md](methods/qualitative.md)
- Scheduled runs: [reports-and-scheduling.md](methods/reports-and-scheduling.md)
- The optional AI copilot: [copilot.md](methods/copilot.md)
