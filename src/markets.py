"""
Derived-market layer.

This module is intentionally additive and read-only with respect to the
calibrated Poisson core. It consumes the `probabilities` dict produced by
`model.analyse()` and derives additional market probabilities that are
mathematically implied by the 1X2 distribution:

    P(Draw)      = 1 - P(Home) - P(Away)        [clamped to [0,1]]
    P(Double 1X) = P(Home) + P(Draw)
    P(Double X2) = P(Away) + P(Draw)

No new modelling. No new data. No fabrication. If `probabilities` is
missing or clamped in a way that makes draw < 0, the derived markets are
skipped for that fixture.

Home/Away Team Over 1.5 goals are NOT derived here because `model.py`
does not expose the raw lambda parameters or the per-side goal
distribution. See the module docstring in `model.py` for the rationale;
adding them requires a one-line change in `model.py` to also emit
`over15_home` / `over15_away`, which is out of scope for this pass.
"""

PROB_FLOOR = 0.001
PROB_CAP = 0.999


def _clamp(x):
    return min(max(x, PROB_FLOOR), PROB_CAP)


def derive(probabilities):
    """
    Given a `probabilities` dict from model.analyse() containing at least
    'home_win' and 'away_win', return a dict of derived market
    probabilities. Returns {} if the input is None or incomplete.
    """
    if not probabilities:
        return {}
    p_home = probabilities.get("home_win")
    p_away = probabilities.get("away_win")
    if p_home is None or p_away is None:
        return {}

    p_draw = 1.0 - p_home - p_away
    # If the model's home+away already exceeds 1 (shouldn't happen after
    # PROB_CAP clamping, but guard anyway), the draw is undefined.
    if p_draw < 0.0:
        return {}

    return {
        "draw":       _clamp(p_draw),
        "double_1x":  _clamp(p_home + p_draw),
        "double_x2":  _clamp(p_away + p_draw),
    }