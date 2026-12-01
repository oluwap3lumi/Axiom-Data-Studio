# Synthetic commercial data — SYNTHETIC, not real business data

`commercial.py` (generator v1, standard library only, default seed 42) writes `orders_<rows>.csv`:

| Field | Unit / type | Generating process |
|---|---|---|
| `order_id` | integer | 100000 + row index (unique) |
| `customer_id` | string | `C` + uniform integer in [1, max(1, rows/8)] |
| `region` | string | uniform over North/South/East/West/Central |
| `channel` | string | uniform over store/online/partner |
| `order_date` | ISO date | 2024-01-01 + uniform 0–364 days |
| `quantity` | integer (units) | uniform 1–12 |
| `unit_price` | currency, 2 dp (unspecified currency) | uniform 2.00–250.00 |
| `discount_rate` | fraction | 0 with p=1/2, else 0.05/0.10/0.15 each p=1/6 |
| `amount` | currency, 2 dp | `round(quantity × unit_price × (1 − discount_rate), 2)` |
| `is_returned` | boolean | true with p=0.04 |

Ground truth for large variants is the generating process above; small golden fixtures with hand-derived expected values live in `tests/fixtures/`.

```powershell
pnpm demo:seed                     # 1,000 rows into examples/data (git-ignored)
uv run python examples/synthetic/commercial.py --rows 100000 --seed 42
```
