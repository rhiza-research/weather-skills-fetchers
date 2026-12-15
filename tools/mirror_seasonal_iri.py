"""Mirror the IRI seasonal streams seasonal-fetch reads, cropped to a box, as Zarr stores.

Each store keeps IRI's own layout for one stream and variable (the raw L, M, Y, X; S as
each init month's first day, since IRI's 360-day month counts do not decode), one init
and one lead per chunk, at seasonal-fetch's ``mirror_url`` under
--dest. Runs resume: inits already in a store are skipped. Inits from the current
month are left to IRI, which may still be adding members. Adapted from the NMME mirror
script in ACCORD's acmadDL (https://github.com/ACMAD-Niamey/acmadDL, MIT, © accord-research).

  uv run --with xarray --with netcdf4 --with zarr --with gcsfs --with weather-skills-core \\
      tools/mirror_seasonal_iri.py --dest gs://sheerwater-public-datalake/seasonal/iri [--model ccsm4 ...]
"""

import argparse
import datetime as dt
import importlib.util
import sys
import time
from pathlib import Path

import numpy as np
import xarray as xr

_spec = importlib.util.spec_from_file_location(
    "seasonal_fetch", Path(__file__).resolve().parents[1] / "skills/seasonal-fetch/scripts/fetch.py"
)
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)

INITS_PER_WRITE = 12


def mirror_stream(path, var, dest, bbox):
    store = F.mirror_url(path, var).replace(F.MIRROR, dest.rstrip("/"))
    src = xr.open_dataset(F.iri_url(path, var), engine="netcdf4", decode_times=False)
    months = F.init_months(src["S"])
    this_month = np.datetime64(dt.date.today().strftime("%Y-%m"), "M")
    try:
        done = set(F.init_months(xr.open_zarr(store, decode_times=False)["S"]).tolist())
    except (FileNotFoundError, KeyError, ValueError):
        done = set()
    todo = [i for i, m in enumerate(months) if m < this_month and m.tolist() not in done]
    if done and todo and months[todo[0]].tolist() < max(done):
        raise SystemExit(
            f"{store} lacks inits before its last one; appends must stay in S order: rewrite it"
        )
    print(
        f"{path}/.{var} -> {store}: {len(todo)} of {len(months)} inits to copy",
        file=sys.stderr,
        flush=True,
    )
    y, x_runs = F._box_runs(src["Y"].values, src["X"].values, bbox)
    for start in range(0, len(todo), INITS_PER_WRITE):
        batch = todo[start : start + INITS_PER_WRITE]
        s = slice(batch[0], batch[-1] + 1)  # todo is contiguous: every init before this month
        t0 = time.time()
        for attempt in range(4):
            try:
                piece = xr.concat([src[[var]].isel(S=s, Y=y, X=x).load() for x in x_runs], dim="X")
                break
            except (OSError, RuntimeError) as exc:  # IRI drops DAP transfers under load
                if attempt == 3:
                    raise
                print(f"  {months[batch[0]]}: {exc}; retrying", file=sys.stderr, flush=True)
                time.sleep(15 * (attempt + 1))
        piece = piece.assign_coords(
            S=("S", months[s].astype("datetime64[ns]"), {"long_name": "Forecast Start Time"})
        )
        for name in piece.variables:
            piece[name].encoding = {}
        if not done:
            chunks = tuple(1 if d in ("S", "L") else piece.sizes[d] for d in piece[var].dims)
            encoding = {
                var: {"chunks": chunks},
                "S": {"units": "days since 1960-01-01", "calendar": "standard"},
            }
            piece.to_zarr(store, mode="w", consolidated=True, encoding=encoding)
            done.add(months[batch[0]].tolist())
        else:
            piece.to_zarr(store, append_dim="S", consolidated=True)
        print(
            f"  {months[batch[0]]}..{months[batch[-1]]}: {piece.nbytes / 1e6:.0f} MB, {time.time() - t0:.0f} s",
            file=sys.stderr,
            flush=True,
        )


def main(argv=None):
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--dest", default=F.MIRROR.replace("https://storage.googleapis.com/", "gs://"))
    ap.add_argument(
        "--model", action="append", choices=sorted(F.MODELS), help="Default: every model."
    )
    ap.add_argument(
        "--variable",
        "-v",
        action="append",
        choices=sorted(F._UNITS),
        help="Default: every variable.",
    )
    args = ap.parse_args(argv)
    for model in args.model or sorted(F.MODELS):
        streams, names = F.MODELS[model]
        for variable in args.variable or sorted(F._UNITS):
            for path in streams:
                mirror_stream(path, names[variable], args.dest, F.MIRROR_BBOX)
    return 0


if __name__ == "__main__":
    sys.exit(main())
