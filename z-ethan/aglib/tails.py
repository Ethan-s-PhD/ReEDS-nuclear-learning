"""Horizon-B tail paths (protocol A24), with the leakage-rate and VSL-growth sensitivities.

Horizon B holds each flow's 2050 value flat after 2050. This module replaces that flat tail with a set of
paths and two tail lengths, and rebuilds the annual ledger of one pair (the ``out`` dict of
``ledger.pair``) on each. Every flow line of every actor gets the same rule, so the linear checks (C3 and
the view identities) hold in each tail year. Lumps stay whole in their build year, as in horizon B.

Notation (protocol A24): u = t - 2050, v0 = the 2050 value, b = the ordinary-least-squares slope of the
line over the solve years 2041, 2044, 2047 and 2050.
  flat      v0
  straight  v0 + k*b*u                          k in {+1, +0.5, -0.5, -1}
  damped    v0 + k*b*tau*(1 - exp(-u/tau))      tau = h/ln 2, half-life h in {5, 10, 20} years
  fade      v0*(1 - u/T)                        linear to zero at the end of a tail of T years
No path is capped or floored: a line that crosses zero is kept as computed (Ethan, 2026-12-01).

Carbon treatments:
  "dollar"  the GHG line's dollar value follows the path (the 2050 carbon value is frozen in the flat path).
  "tonnes"  the change in tonnes of each gas follows the path and is valued at EPA 2023's yearly value
            through 2080, then at the 2080 value. With the flat path and a 30-year tail this is horizon B.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from aglib import ledger as L

SLOPE_YEARS = (2041, 2044, 2047, 2050)
KS = (1.0, 0.5, -0.5, -1.0)
HALF_LIVES = (5, 10, 20)
TAIL_YEARS = (30, 60)
CARBON = ("dollar", "tonnes")
LEAK_COLUMN = "Alvarez2018_30by2030"          # GSw_MethaneLeakageScen of every run (switches.csv)


def paths() -> list[tuple]:
    """The 18 tail paths as (shape, k, h)."""
    out = [("flat", None, None)]
    out += [("straight", k, None) for k in KS]
    out += [("damped", k, h) for h in HALF_LIVES for k in KS]
    out += [("fade", None, None)]
    return out


def path_label(shape, k, h) -> str:
    if shape in ("flat", "fade"):
        return shape
    lab = f"{shape} k={k:+g}"
    return lab + (f" h={h}" if shape == "damped" else "")


def key(tail: int, carbon: str, shape, k, h) -> str:
    """The horizon key that ``ledger.views`` writes into its ``horizon`` column."""
    return f"T{tail}|{carbon}|{path_label(shape, k, h)}"


def parse_key(s: str) -> dict:
    t, c, p = s.split("|")
    return dict(tail=int(t[1:]), carbon=c, path=p)


def years(tail: int) -> np.ndarray:
    return np.arange(2026, 2051 + tail)


def slope(s: pd.Series) -> float:
    """OLS slope of a by-solve-year series over SLOPE_YEARS."""
    x = np.array(SLOPE_YEARS, dtype=float)
    y = s.reindex(SLOPE_YEARS).values.astype(float)
    if np.isnan(y).any():
        raise ValueError(f"slope years missing from the series: {s.index.tolist()}")
    return float(np.polyfit(x, y, 1)[0])


def tail_values(v0: float, b: float, shape, k, h, tail: int) -> np.ndarray:
    u = np.arange(1, tail + 1, dtype=float)
    if shape == "flat":
        return np.full(tail, v0)
    if shape == "straight":
        return v0 + k * b * u
    if shape == "damped":
        tau = h / np.log(2.0)
        return v0 + k * b * tau * (1.0 - np.exp(-u / tau))
    if shape == "fade":
        return v0 * (1.0 - u / tail)
    raise ValueError(shape)


def flow_ext(s: pd.Series, shape, k, h, tail: int) -> np.ndarray:
    """A by-solve-year flow on 2026..2050+tail: horizon A's interpolation to 2050, then the path."""
    s = s[s.index >= 2026].sort_index()
    a = np.interp(L.Y_A, s.index.values.astype(float), s.values.astype(float))
    return np.concatenate([a, tail_values(a[-1], slope(s), shape, k, h, tail)])


def ext_from_annual(a: np.ndarray, solve: np.ndarray, shape, k, h, tail: int) -> np.ndarray:
    """The same, from a horizon-A annual line (2026..2050) whose solve-year values are the series."""
    s = pd.Series(a[np.isin(L.Y_A, solve)], index=L.Y_A[np.isin(L.Y_A, solve)])
    return np.concatenate([a, tail_values(a[-1], slope(s), shape, k, h, tail)])


def leakage_path() -> pd.Series:
    d = pd.read_csv(L.paths.REPO / "inputs" / "emission_constraints" / "methane_leakage_rate.csv")
    return d.set_index("t")[LEAK_COLUMN].astype(float)


def leak_factor(rate_alt: float | None, yrs: np.ndarray) -> np.ndarray:
    """Multiplier on upstream CH4 when the leakage rate is ``rate_alt`` instead of the runs' path.
    ReEDS sets upstream CH4 per MMBtu proportional to L/(1-L) (emitrate.csv fills it from the leakage rate),
    so the ratio of L/(1-L) rescales it. ``None`` = the runs' own path (factor 1). After 2050 the path is
    held at its 2050 value."""
    if rate_alt is None:
        return np.ones(len(yrs))
    if isinstance(rate_alt, tuple) and rate_alt[0] == "scale":   # a fixed multiplier on the runs' path
        return np.full(len(yrs), float(rate_alt[1]))
    lp = L.series_on(yrs, leakage_path())
    f = lambda x: x / (1.0 - x)
    return f(rate_alt) / f(lp)


def ghg_line(out: dict, ext: dict, basis: str, shape, k, h, tail: int, carbon: str,
             leak: float | None = None) -> np.ndarray:
    """The environment GHG gain (2004 $ per year) on 2026..2050+tail, at one carbon basis."""
    A = out["A"]
    solve = out["years"]
    yrs = years(tail)
    lf = leak_factor(leak, L.Y_A)
    de = {}
    for g in L.GHG:
        up = A.loc[("emissions", f"{g} upstream")].values * (lf if g == "CH4" else 1.0)
        de[g] = A.loc[("emissions", f"{g} process")].values + up
    if carbon == "tonnes":
        tot = np.zeros(len(yrs))
        for g in L.GHG:
            tot += -ext_from_annual(de[g], solve, shape, k, h, tail) * L.series_on(yrs, ext["scc"][(basis, g)])
        return tot
    if carbon == "dollar":
        a = sum(-de[g] * L.series_on(L.Y_A, ext["scc"][(basis, g)]) for g in L.GHG)
        return ext_from_annual(a, solve, shape, k, h, tail)
    raise ValueError(carbon)


def vsl_factor(g: float, yrs: np.ndarray) -> np.ndarray:
    """Growth of the value of a statistical life at rate g per year from 2026 (1 in 2026)."""
    return (1.0 + g) ** (yrs - 2026)


def annual_tail(out: dict, ext: dict, shape, k, h, tail: int, carbon: str) -> pd.DataFrame:
    """The pair's annual ledger (rows actor, entry; columns 2026..2050+tail) on one tail path. Same rows as
    ``out['B']``; the leakage and VSL sensitivities are applied separately (``env_sensitivities``)."""
    A, B = out["A"], out["B"]
    solve = out["years"]
    kinds = out["delta_accounts"].groupby(["actor", "entry"])["kind"].first()
    yrs = years(tail)
    rows = {}
    for r in B.index:
        if r[0] == "environment" and r[1].startswith("GHG: "):
            rows[r] = ghg_line(out, ext, r[1][len("GHG: "):], shape, k, h, tail, carbon)
        elif kinds.get(r, "flow") == "lump":
            v = np.zeros(len(yrs))
            v[: len(L.Y_A)] = B.loc[r, L.Y_A].values          # whole in the build year; no lump after 2050
            rows[r] = v
        else:
            rows[r] = ext_from_annual(A.loc[r].values, solve, shape, k, h, tail)
    return pd.DataFrame(rows, index=yrs).T


def out_for_tail(out: dict, ext: dict, shape, k, h, tail: int, carbon: str) -> dict:
    """An ``out``-like dict that ``ledger.views`` reads, with the tail horizon under its key."""
    kk = key(tail, carbon, shape, k, h)
    return {"memo_run": out["memo_run"], "memo_base": out["memo_base"], "years": out["years"],
            kk: annual_tail(out, ext, shape, k, h, tail, carbon)}, kk


def env_sensitivities(out: dict, ext: dict, shape, k, h, tail: int, carbon: str,
                      leaks: dict, vsl_g: tuple, bases=None, health=None) -> pd.DataFrame:
    """PVs (2025 $B) of the GHG line at each leakage case and of the health line at each VSL growth rate,
    at the discount rate paired with each carbon basis. Both views count the environment with weight 1, so
    view_alt = view - env_ghg - env_health + env_ghg_alt + env_health_alt."""
    bases = L.SCC_PAIRS if bases is None else {b: L.SCC_PAIRS[b] for b in bases}
    health = L.HEALTH if health is None else health
    A = out["A"]
    yrs = years(tail)
    kk = key(tail, carbon, shape, k, h)
    rows = []
    for basis, rk in bases.items():
        r = L.RATES[rk]
        for lname, lrate in leaks.items():
            v = ghg_line(out, ext, basis, shape, k, h, tail, carbon, lrate)
            rows.append(dict(horizon=kk, scc_basis=basis, rate=rk, line="GHG", case=lname, pv=L.pv(v, "T", r)))
        for hv in health:
            base = ext_from_annual(A.loc[("environment", f"health: {hv}")].values, out["years"], shape, k, h, tail)
            for g in vsl_g:
                rows.append(dict(horizon=kk, scc_basis=basis, rate=rk, line=f"health: {hv}", case=f"VSL +{g:.1%}/yr",
                                 pv=L.pv(base * vsl_factor(g, yrs), "T", r)))
    return pd.DataFrame(rows)
