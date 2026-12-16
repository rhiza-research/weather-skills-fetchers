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

MB_PER_WRITE = 25  # raw size of one IRI read; decoding it holds a few copies in memory


def mirror_stream(path, var, dest, bbox):
    import fsspec

    store = F.mirror_url(path, var).replace(F.MIRROR, dest.rstrip("/"))
    url = F.iri_url(path, var)
    src = F._with_retry(url, lambda: xr.open_dataset(url, engine="netcdf4", decode_times=False))
    months = F.init_months(src["S"])
    this_month = np.datetime64(dt.date.today().strftime("%Y-%m"), "M")
    fs, root = fsspec.core.url_to_fs(store)
    # Only a store that is not there starts afresh: a store that fails to open stops the run.
    exists = fs.exists(f"{root}/zarr.json")
    stored = xr.open_zarr(store, decode_times=False) if exists else None
    # Unwritten init dates read back as fill values, out of order (an append cut off midway).
    if exists and not (np.diff(stored["S"].values.astype(float)) > 0).all():
        raise SystemExit(f"{store} has init dates out of order or unwritten: rewrite it")
    done = F.init_months(stored["S"]).tolist() if exists else []
    todo = [i for i, m in enumerate(months) if m < this_month and m.tolist() not in done]
    if done and todo and months[todo[0]].tolist() < max(done):
        raise SystemExit(
            f"{store} lacks inits before its last one; appends must stay in S order: rewrite it"
        )
    y, x_runs = F._box_runs(src["Y"].values, src["X"].values, bbox)
    cells = sum(x.stop - x.start for x in x_runs) / src.sizes["X"]
    per_write = max(1, int(MB_PER_WRITE * 1e6 // (src[var].isel(S=0, Y=y).nbytes * cells)))
    batches = [todo[k : k + per_write] for k in range(0, len(todo), per_write)]
    # A run stopped mid-append leaves unwritten chunks, which read as NaN: copy that batch again in place.
    last = stored[var].isel(S=slice(-per_write, None), L=0) if exists else None
    if exists and last.isnull().all([d for d in last.dims if d != "S"]).any():
        batches.insert(0, [i for i, m in enumerate(months) if m.tolist() in done[-per_write:]])
    print(
        f"{path}/.{var} -> {store}: {len(todo)} of {len(months)} inits to copy",
        file=sys.stderr,
        flush=True,
    )
    for batch in batches:
        s = slice(batch[0], batch[-1] + 1)  # batches are contiguous: every init before this month
        t0 = time.time()
        piece = F._with_retry(
            f"{url} {months[batch[0]]}",
            lambda s=s: xr.concat([src[[var]].isel(S=s, Y=y, X=x).load() for x in x_runs], dim="X"),
        )
        piece = piece.assign_coords(
            S=("S", months[s].astype("datetime64[ns]"), {"long_name": "Forecast Start Time"})
        )
        for name in piece.variables:
            piece[name].encoding = {}
        if not exists:
            chunks = tuple(1 if d in ("S", "L") else piece.sizes[d] for d in piece[var].dims)
            encoding = {
                var: {"chunks": chunks},
                "S": {"units": "days since 1960-01-01", "calendar": "standard"},
            }
            piece.to_zarr(store, mode="w", consolidated=True, encoding=encoding)
            exists = True
        elif months[batch[0]].tolist() in done:
            n = len(done)
            piece = piece.drop_vars([v for v in piece.variables if "S" not in piece[v].dims])
            piece.to_zarr(store, region={"S": slice(n - len(batch), n)})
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
