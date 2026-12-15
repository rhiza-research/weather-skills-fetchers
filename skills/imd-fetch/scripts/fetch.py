# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "weather-skills-core>=0.4.2",
#   "zarr>=3",
#   "gcsfs",
# ]
# ///
"""Fetch IMD daily gridded station rainfall over India as a weather-skills Zarr."""

import sys
from datetime import date

from weather_skills_core import DataError, UsageError, weather_skill
from weather_skills_core.cf import stamp_cf_attrs
from weather_skills_core.standard_utils import bbox_subset
from weather_skills_core.units import (
    precip_amounts_to_rates,
    stamp_data_interval,
    to_standard_units,
)

# Auto-populated by the version-bump CI workflow. Do not edit manually.
_SKILL_VERSION = "0.0.1"

# Sheerwater's public mirror of IMD Pune's yearly NetCDF files as one Zarr; -999 is already NaN.
_STORE = "gs://sheerwater-public-datalake/imd-gridded-stations/precip_daily_025.zarr"
_STORAGE_OPTIONS = {"token": "anon"}
_START = date(1901, 1, 1)


def _open_store():
    import xarray as xr

    try:
        return xr.open_zarr(_STORE, storage_options=_STORAGE_OPTIONS, chunks=None)
    except Exception as exc:  # noqa: BLE001
        raise DataError(
            f"could not open the IMD store {_STORE} ({type(exc).__name__}: {exc}). "
            "Check network access to Google Cloud Storage; the bucket is public."
        ) from None


@weather_skill(name="imd-fetch", version=_SKILL_VERSION)
@weather_skill.argument("--start-time", required=True)
@weather_skill.argument("--end-time", required=True)
@weather_skill.argument(
    "--bbox",
    help=(
        "N/W/S/E bounding box inside 38.5N/66.5E/6.5N/100E. Omit for the whole India grid. "
        "Use resolve-region to turn a state or country into this value."
    ),
)
@weather_skill.argument(
    "--probe-latest",
    action="store_true",
    probe=True,
    help="Print the last day in the archive (YYYY-MM-DD) on stdout and exit.",
)
def fetch(start_time, end_time, bbox, probe_latest, **kwargs):
    """Fetch IMD daily gridded station rainfall over India as a weather-skills Zarr."""
    import numpy as np

    if probe_latest:
        print(str(_open_store()["time"].values[-1])[:10])
        return

    if start_time < _START:
        raise UsageError(
            f"--start-time {start_time} is before the IMD archive's first day {_START}."
        )

    ds = _open_store().rename(lat="latitude", lon="longitude", rainfall="precip")
    last = ds["time"].values[-1]
    ds = ds[["precip"]].sel(time=slice(np.datetime64(start_time), np.datetime64(end_time)))
    if not ds.sizes["time"]:
        raise DataError(
            f"the IMD archive has no day in {start_time} -> {end_time}; it runs from "
            f"{_START} to {str(last)[:10]} and is extended once a year."
        )
    if np.datetime64(end_time) > last:
        print(
            f"imd-fetch: the archive ends {str(last)[:10]}; days after it are absent, not filled.",
            file=sys.stderr,
        )
    if bbox is not None:
        ds = bbox_subset(ds, bbox, lat_dim="latitude", lon_dim="longitude")

    try:
        out = ds.load()
    except Exception as exc:  # noqa: BLE001
        raise DataError(f"failed reading the IMD store ({type(exc).__name__}: {exc}).") from None

    # The source is a 24 h total in mm (cell_methods "time: sum"); write it as a rate.
    out["precip"].attrs = {"units": "mm", "long_name": "IMD gridded daily rainfall"}
    out = precip_amounts_to_rates(out, interval="1 day")
    out["precip"] = out["precip"].astype("float32")  # the division upcasts; keep source precision
    out = to_standard_units(out, variables=["precip"])
    out.attrs = {
        "Conventions": "CF-1.13",
        "institution": "India Meteorological Department, Pune",
        "source": _STORE,
        "references": "Pai, D.S., et al. (2014), MAUSAM 65(1), 1-18",
        "weather_skills_source": "imd",
    }
    stamp_cf_attrs(out)
    return stamp_data_interval(out, period="1 day")


if __name__ == "__main__":
    fetch()
