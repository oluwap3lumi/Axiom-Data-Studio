# Test fixtures (SYNTHETIC)

All files here are hand-written synthetic data with independently derived expected values.
They contain no real company or personal data.

| File | Purpose |
|---|---|
| `orders_golden.csv` | 8 orders: 1 exact duplicate row (order 1004), duplicate key, 1 null amount, 1 null quantity, 1 null region, quoted comma, UTF-8 non-ASCII (`Nörd`). Expected statistics are documented in `tests/golden/test_profile_golden.py`. |
| `orders_malformed.csv` | invalid date (line 3), non-numeric amount (line 4), too many columns (line 5), escaped quotes (line 6). |
| `orders_semicolon_latin1.csv` | `;` delimiter, Latin-1 encoding, comma decimal text. |
| `orders_utf16.csv` | UTF-16 with BOM, CJK text. |
| `special_floats.csv` | NaN, +inf, -inf and a null in numeric columns. |
| `orders.csv` + `customers.csv` | P2 workflow gate. 8 orders (1 refunded, 1 for unknown customer C05), 4 customers. Paid revenue by segment (hand-computed): Retail 396.50 (4 orders: 120.50+200.25+15.75+60.00), Wholesale 160.00 (2), unmatched 95.00 (1). |
