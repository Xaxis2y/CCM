# CCM v0.60.21 accuracy and interpretation

This revision corrects numerical and data-handling defects. It does not establish field prediction accuracy. The CRS integration remains a preview.

## Corrections

- CSV locomotion 0 remains wheeled instead of becoming tracked. This affects the displayed MMP estimate.
- Stochastic P_GO now includes fixed vegetation and water constraints and the configured speed threshold. Water or non-overridable stems therefore give zero passability.
- Missing soil or slope evidence gives NULL P_GO, with an explicit warning, rather than an unsupported 100% probability. NULL means not assessed.
- The unsupported centroid token is replaced with documented SHAPE@XY, whose tuples are unpacked as x/y for spatial moisture instead of accessing nonexistent X/Y properties and falling back to global moisture.
- Speed Made Good area statistics use the same NO GO precedence as the mapped classes when an unusually high NO GO threshold is selected.

## Reading results

P_GO is conditional Monte Carlo passability under this model and its assumed variation. It is not the probability of belonging to the GO speed class, nor a field-calibrated success probability. Deterministic SpeedKMH/Mobility can still be optimistic where factors are missing: inspect data coverage, warnings and NULL probabilities. Missing observations must not be interpreted as confirmation of GO.

## Improving physical accuracy

Collect independent vehicle trials by terrain, soil moisture and season: vehicle configuration/load, coordinates, timestamp, measured slope, soil observations, vegetation, observed speed and pass/fail. Reserve entire areas or dates for validation before calibration. Fit coefficients on calibration observations only. Compare predicted and observed speed using absolute error and bias, and compare pass/fail using a confusion matrix that reports false GO explicitly. Record the coverage of missing predictions instead of silently dropping them. Compare the current model with a simple baseline on the same held-out observations. Adopt changes only when they improve held-out performance without unacceptable false GO. Acceptance limits must be selected for the intended use.

Analytical tests establish arithmetic consistency; synthetic ArcPy tests establish processing behavior. Neither replaces these independent field observations. Live weather service availability and data accuracy require separate validation from the controlled offline moisture-grid test.
