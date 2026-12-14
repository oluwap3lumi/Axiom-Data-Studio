# Mechanistic lab (P5B)

Code lives in `packages/engine/src/axiom_engine/mechanistic/`. There are two entry points:
- `POST /api/v1/mechanistic/simulate`: data-free and synchronous, bounded to 2,000 points.
- The registry method `mech.fit`: runner job, `axiom analyze`, workflow node and the **Mechanistic** page.

`GET /api/v1/mechanistic/templates` lists the templates.

## Templates (equations are reviewed code; nothing is parsed or evaluated from input)

| Template | Equations | Parameters (dimension, hard bounds) | Structural assumptions |
|---|---|---|---|
| `first_order_decay` | dX/dt = −k·(X − X∞); X(0) = X₀. Analytic solution: X(t) = X∞ + (X₀ − X∞)·e^(−k·t) | k: rate, [0, 1e6]; X∞: state, [−1e12, 1e12] | first-order kinetics; constant k and X∞; no interventions during the period |
| `inventory_stock_flow` | dS/dt = p − D(t) − λ·S; S(0) = S₀; D(t) is observed demand, linearly interpolated | p: state/time, [0, 1e12]; λ: rate, [0, 1e6] | constant production; demand served from stock; losses proportional to stock; linear demand between observations |

## Units and bounds

The model has a **time unit** (`s`, `min`, `h`, `day` or `week`) and a **state unit** (a free label such as `units`, `%` or `mg/L`).

Every parameter is entered with a unit string, which is checked against the parameter's dimension and then converted to model units:
- `rate`: `1/<time>`, e.g. `1/day` → `1/h`.
- `state`: must equal the state unit.
- `state_rate`: `<state>/<time>`.

The following are refused:
- **Wrong dimension, unknown time unit, or another state unit:** `unit_error`.
- **Values outside the hard bounds or the user's search bounds:** `parameter_out_of_bounds`.
- **Data columns declaring a different unit than the model expects:** `unit_mismatch`. The state column must be in the state unit; the demand column in state/time.

Date and timestamp time columns become elapsed time in the model unit. Numeric time columns take an explicit `time_column_unit`.

## Simulation

The model is solved with SciPy `solve_ivp`. Method and tolerances are chosen by the user: LSODA (default), RK45, Radau or BDF, with `rtol` and `atol`. Solver failure or non-finite output is refused.

Where an analytic solution exists, it is evaluated at the same times and the maximum absolute difference is reported.

## Calibration (`mech.fit`)

| Step | Rule |
|---|---|
| Data | Complete cases on time, state and driver, sorted by time. Repeated times are refused. |
| Holdout | The latest ⌈fraction·n⌉ observations (default 20 %) never enter calibration. At least (free quantities + 3) training points are required. |
| Free quantities | Parameters marked `fit`, and optionally the initial state. All other parameters are **structural** (fixed by the user) and labelled so. |
| Estimation | Bounded nonlinear least squares: SciPy `least_squares`, TRF, `x_scale='jac'`. The finite-difference step is max(1e-6, √rtol), so the Jacobian is not dominated by solver error (see the defect below). |
| Uncertainty | SE = √diag(s²·(JᵀJ)⁻¹), with s² = SSR / (n_train − p). The 95 % interval uses the t-distribution. These are local, asymptotic intervals. If cond(JᵀJ) > 1e12 the SE is null with "not identifiable". Correlations above 0.95 are flagged. |
| Checks | Each is reported as a check result. **Bounds:** a value ending at a search bound is flagged, because the bound constrains it rather than the data. **Errors:** lag-1 residual autocorrelation above 0.5 signals systematic, i.e. structural, misfit. **Solver accuracy:** numerical against analytic error must be ≤ 1e-4 × scale. |
| Outputs | Parameters table (value, model unit, role, SE, search bounds). Training RMSE; holdout RMSE and MAE against persistence (last training value). Trajectory chart (observed, model, holdout boundary). Local normalised sensitivities (∂X/∂p)·(p/X) averaged over time, plus the final state at ±10 % per parameter. |
| Wording | The equations are labelled structural assumptions, not findings; fitted values are labelled empirical estimates. "A good fit does not establish that this mechanism is the true one." |

## Validation (`tests/mechanistic/test_mechanistic.py`)

| Test | Result |
|---|---|
| Analytic vs numerical first-order solution (rtol 1e-10) | agree to 1e-7 for LSODA, RK45, Radau and BDF |
| Unit conversion (rate per day simulated in hours) | trajectories agree to 1e-5; conversions are exact |
| Unit and bound errors | refused: wrong dimension, unknown time unit, foreign state unit, negative rate, value outside its search bounds, missing parameter, column unit mismatch |
| Known decay (k = 0.15/day, X∞ = 10, noise SD 0.5) | both are inside their 95 % CIs, \|k̂ − 0.15\| < 0.01, and the holdout beats persistence |
| Inventory (p = 50 units/day, λ = 0.02/day, noise SD 1) | both recovered inside their 95 % CIs |
| A fixed parameter | labelled structural |
| A fitted value at its bound | flagged |
| Wrong structure (linear data, pure decay) | flagged by residual autocorrelation |
| API | template list; simulation; `unit_error` returns 422 |

Defect found while testing: the inventory calibration first returned its starting values unchanged. The default finite-difference step (about 1e-8) was below the ODE solver's error level, so the Jacobian was noise. The step is now tied to the solver tolerance, and the recovery test guards against regression.
