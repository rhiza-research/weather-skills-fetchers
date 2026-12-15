# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "weather-skills-core>=0.4.2",
#   "netCDF4",
#   "zarr>=3",
#   "fsspec",
#   "aiohttp",
# ]
# ///
"""Fetch NMME or C3S seasonal forecasts and hindcasts (season means) as a weather-skills Zarr.

The model list and IRI stream layout follow ACCORD's acmadDL (https://github.com/ACMAD-Niamey/acmadDL, MIT, © accord-research).
"""

import sys
import time

from weather_skills_core import DataError, UsageError, weather_skill
from weather_skills_core.cf import stamp_cf_coords
from weather_skills_core.standard_utils import apply_write_encoding, ensure_normalized_longitude
from weather_skills_core.units import convert_dataarray

# Auto-populated by the version-bump CI workflow. Do not edit manually.
_SKILL_VERSION = "0.0.1"

IRI = "https://iridl.ldeo.columbia.edu"
# Public Zarr copy of the streams below in IRI's own layout, cropped to MIRROR_BBOX
# (made by tools/mirror_seasonal_iri.py). Inits it lacks come from IRI.
MIRROR = "https://storage.googleapis.com/sheerwater-public-datalake/seasonal/iri"
MIRROR_BBOX = (40.0, -20.0, -40.0, 55.0)  # N/W/S/E

_NMME = "SOURCES/.Models/.NMME"
_C3S = "SOURCES/.EU/.Copernicus/.CDS/.C3S"
_NMME_VARS = {"precip": "prec", "t2m": "tref"}
_C3S_VARS = {"precip": "prcp", "t2m": "t2m"}
# Each model's IRI streams, searched in order for an init.
MODELS = {
    "ccsm4": ([f"{_NMME}/.COLA-RSMAS-CCSM4/.MONTHLY"], _NMME_VARS),
    "cesm1": ([f"{_NMME}/.COLA-RSMAS-CESM1/.MONTHLY"], _NMME_VARS),
    "cansips-ic4": (
        [f"{_NMME}/.CanSIPS-IC4/.HINDCAST/.MONTHLY", f"{_NMME}/.CanSIPS-IC4/.FORECAST/.MONTHLY"],
        _NMME_VARS,
    ),
    "cfsv2": (
        [
            f"{_NMME}/.NCEP-CFSv2/.HINDCAST/.PENTAD_SAMPLES/.MONTHLY",
            f"{_NMME}/.NCEP-CFSv2/.FORECAST/.PENTAD_SAMPLES/.MONTHLY",
        ],
        _NMME_VARS,
    ),
    "geos-s2s": (
        [f"{_NMME}/.NASA-GEOSS2S/.HINDCAST/.MONTHLY", f"{_NMME}/.NASA-GEOSS2S/.FORECAST/.MONTHLY"],
        _NMME_VARS,
    ),
    "spear": (
        [f"{_NMME}/.GFDL-SPEAR/.HINDCAST/.MONTHLY", f"{_NMME}/.GFDL-SPEAR/.FORECAST/.MONTHLY"],
        _NMME_VARS,
    ),
    "ecmwf-seas51": (
        [f"{_C3S}/.ECMWF/.SEAS51/.hindcast", f"{_C3S}/.ECMWF/.SEAS51/.forecast"],
        _C3S_VARS,
    ),
    "dwd-gcfs2p2": (
        [f"{_C3S}/.DWD/.GCFS2p2/.hindcast", f"{_C3S}/.DWD/.GCFS2p2/.forecast"],
        _C3S_VARS,
    ),
    "meteofrance-sys9": (
        [f"{_C3S}/.Meteo_France/.System9/.hindcast", f"{_C3S}/.Meteo_France/.System9/.forecast"],
        _C3S_VARS,
    ),
}
_UNITS = {"precip": "mm day-1", "t2m": "degree_Celsius"}
_LONG_NAMES = {"precip": "Precipitation rate", "t2m": "2 m air temperature"}
_STANDARD_NAMES = {"precip": "lwe_precipitation_rate", "t2m": "air_temperature"}
_IRI_UNITS = {"mm/day": "mm day-1", "Kelvin_scale": "K"}  # IRI spellings pint does not know
_MONTHS = "JFMAMJJASOND" * 2
_RETRY_SLEEPS_S = (10.0, 30.0, 60.0)


def iri_url(path, var):
    return f"{IRI}/{path}/.{var}/dods"


def mirror_url(path, var):
    """The mirror store for one IRI stream and variable: the IRI path without SOURCES and dots."""
    return f"{MIRROR}/{path.removeprefix('SOURCES/').replace('/.', '/').lstrip('.')}/{var}.zarr"


def init_months(s):
    """IRI ``S`` values (months or days since a date) → datetime64[M] init months."""
    import numpy as np

    units = s.attrs.get("units", "")
    step, _, origin = units.partition(" since ")
    values = np.asarray(s.values, dtype=float)
    if step == "months":
        return np.datetime64(origin[:7], "M") + np.floor(values + 1e-6).astype(int)
    per_day = {"days": 1, "hours": 24, "minutes": 1440, "seconds": 86400}.get(step)
    if per_day is None or not origin:
        raise DataError(f"unexpected IRI S units {units!r}")
    days = np.datetime64(origin[:10], "D") + np.floor(values / per_day + 1e-6).astype(
        "timedelta64[D]"
    )
    return days.astype("datetime64[M]")


def _season(target):
    """Month initials (MAM, JJAS, OND, DJF) → list of month numbers."""
    pos = _MONTHS.find(target.upper())
    if not 2 <= len(target) <= 12 or pos < 0:
        raise UsageError(
            f"--target {target!r} is not consecutive month initials such as MAM, JJAS or OND"
        )
    return [(pos + i) % 12 + 1 for i in range(len(target))]


def _with_retry(label, fn):
    for attempt in range(len(_RETRY_SLEEPS_S) + 1):
        try:
            return fn()
        except (OSError, RuntimeError) as exc:  # IRI drops DAP transfers under load
            if attempt == len(_RETRY_SLEEPS_S):
                raise DataError(
                    f"IRI kept failing for {label} ({exc}); retry in a few minutes"
                ) from exc
            print(f"{label}: {exc}; retrying", file=sys.stderr)
            time.sleep(_RETRY_SLEEPS_S[attempt])


def _box_runs(lat, lon, bbox):
    """Positions inside N/W/S/E: latitude as one slice, longitude as contiguous runs (fewer DAP requests)."""
    import numpy as np

    north, west, south, east = bbox
    yi = np.where((lat >= south) & (lat <= north))[0]
    x = ((lon + 180.0) % 360.0) - 180.0
    xi = (
        np.where((x >= west) & (x <= east))[0]
        if west <= east
        else np.where((x >= west) | (x <= east))[0]
    )
    if not len(yi) or not len(xi):
        raise UsageError(f"--bbox {north}/{west}/{south}/{east} holds no grid cells")
    breaks = np.where(np.diff(xi) != 1)[0] + 1
    return slice(int(yi[0]), int(yi[-1]) + 1), [
        slice(int(r[0]), int(r[-1]) + 1) for r in np.split(xi, breaks)
    ]


def _read(src, var, s_idx, leads, bbox):
    """One stream's inits ``s_idx`` and leads ``leads`` over ``bbox`` (or everything), loaded."""
    import xarray as xr

    da = src[var].isel(S=s_idx, L=leads)
    if bbox is None:
        return da.load()
    y, x_runs = _box_runs(src["Y"].values, src["X"].values, bbox)
    return xr.concat([da.isel(Y=y, X=x).load() for x in x_runs], dim="X")


@weather_skill(name="seasonal-fetch", version=_SKILL_VERSION)
@weather_skill.argument(
    "--model", required=True, choices=sorted(MODELS), help="Seasonal forecast system."
)
@weather_skill.argument("--date", required=True, help="Init month, as its first day: YYYY-MM-01.")
@weather_skill.argument(
    "--target", required=True, help="Target season as month initials: MAM, JJAS, OND, ..."
)
@weather_skill.argument(
    "--hindcast",
    nargs=2,
    type=int,
    metavar=("FIRST", "LAST"),
    help="Fetch the same init month in each of these years instead of the --date forecast.",
)
@weather_skill.argument("--bbox")
@weather_skill.argument("--variable", "-v", choices=sorted(_UNITS), default="precip")
def fetch(model, date, target, hindcast, bbox, variable, **kwargs):
    """Fetch NMME or C3S seasonal forecasts and hindcasts (season means) as a weather-skills Zarr."""
    import numpy as np
    import xarray as xr

    if date.day != 1:
        raise UsageError(
            f"--date is the init month's first day (YYYY-MM-01), got {date.isoformat()}"
        )
    months = _season(target)
    lead0 = (months[0] - date.month) % 12
    leads_wanted = [lead0 + i for i in range(len(months))]
    init = np.datetime64(f"{date.year:04d}-{date.month:02d}", "M")
    if hindcast:
        first, last = hindcast
        if first > last:
            raise UsageError(f"--hindcast {first} {last}: FIRST must not be after LAST")
        inits = np.array(
            [np.datetime64(f"{y:04d}-{date.month:02d}", "M") for y in range(first, last + 1)]
        )
    else:
        inits = np.array([init])

    streams, names = MODELS[model]
    var = names[variable]
    in_mirror_box = bbox is not None and (
        bbox[0] <= MIRROR_BBOX[0]
        and bbox[2] >= MIRROR_BBOX[2]
        and bbox[1] >= MIRROR_BBOX[1]
        and bbox[3] <= MIRROR_BBOX[3]
    )
    pieces, todo, latest = [], list(inits), None
    for path in streams:
        if not todo:
            break
        sources = []
        if in_mirror_box:
            try:
                sources.append(
                    (
                        "mirror",
                        xr.open_dataset(
                            mirror_url(path, var), engine="zarr", chunks=None, decode_times=False
                        ),
                    )
                )
            except Exception as exc:  # noqa: BLE001 -- the mirror is a shortcut; IRI has everything
                print(
                    f"mirror {mirror_url(path, var)} unavailable ({type(exc).__name__}); reading IRI",
                    file=sys.stderr,
                )
        sources.append(("iri", None))
        for name, src in sources:
            if not todo:
                break
            if src is None:
                url = iri_url(path, var)
                # No dask chunking: chunked OPeNDAP reads return zeros.
                src = _with_retry(
                    url, lambda url=url: xr.open_dataset(url, engine="netcdf4", decode_times=False)
                )
            s_months = init_months(src["S"])
            latest = s_months.max() if latest is None else max(latest, s_months.max())
            have = [m for m in todo if m in s_months]
            if not have:
                continue
            lead_pos = [
                int(np.argmin(np.abs(src["L"].values - (lead + 0.5)))) for lead in leads_wanted
            ]
            if any(
                abs(float(src["L"].values[p]) - (lead + 0.5)) > 0.01
                for p, lead in zip(lead_pos, leads_wanted, strict=True)
            ):
                raise UsageError(
                    f"{model} forecasts reach {float(src['L'].values.max()) + 0.5:g} months ahead; {target} from a "
                    f"{date.strftime('%B')} start needs {leads_wanted[-1] + 1}"
                )
            s_idx = [int(np.where(s_months == m)[0][0]) for m in have]
            print(f"{model}: {len(have)} init(s) from {name} {path}", file=sys.stderr)
            da = _with_retry(
                f"{model} {path}",
                lambda src=src, s_idx=s_idx, lead_pos=lead_pos: _read(
                    src, var, s_idx, lead_pos, bbox
                ),
            )
            da = da.assign_coords(S=("S", np.array(have, dtype="datetime64[ns]")))
            pieces.append(da.mean("L", skipna=False, keep_attrs=True))
            todo = [m for m in todo if m not in have]

    if todo:
        raise DataError(
            f"{model} has no {variable} for init(s) {', '.join(str(m) for m in todo)}; its latest init at IRI "
            f"is {latest}"
        )
    members = {p.sizes.get("M") for p in pieces}
    if len(members) > 1:
        raise UsageError(
            f"the requested years come from {model} streams with different ensemble sizes {sorted(members)}; "
            "narrow --hindcast to one stream's years"
        )
    da = xr.concat(pieces, dim="S").sortby("S") if len(pieces) > 1 else pieces[0]
    da = da.squeeze(
        [d for d in da.dims if d not in ("S", "M", "Y", "X") and da.sizes[d] == 1], drop=True
    )  # tref's height
    da = da.rename({"S": "time", "M": "number", "Y": "latitude", "X": "longitude"})
    da = da.drop_vars(
        [c for c in da.coords if c not in ("time", "number", "latitude", "longitude")]
    )
    da = da.transpose("time", "number", "latitude", "longitude")
    units = da.attrs.get("units", "")
    da.attrs = {"units": _IRI_UNITS.get(units, units)}
    da, _ = convert_dataarray(da, _UNITS[variable])
    # The step is the season, from its first day to the day after its last, counted from --date.
    season = init + np.arange(lead0, lead0 + len(months) + 1).astype("timedelta64[M]")
    edges = (season.astype("datetime64[D]") - np.datetime64(date.isoformat())).astype(
        "timedelta64[ns]"
    )
    da = da.expand_dims(step=[edges[0]], axis=1)
    if not hindcast:
        da = da.squeeze("time")
    da.attrs.update(
        units=_UNITS[variable],
        long_name=f"{target.upper()} mean {_LONG_NAMES[variable].lower()}",
        standard_name=_STANDARD_NAMES[variable],
        target_season=target.upper(),
        init_month=int(date.month),
    )
    ds = ensure_normalized_longitude(da.to_dataset(name=variable), lon_dim="longitude").sortby(
        "latitude"
    )
    ds = ds.assign_coords(step_bounds=(("step", "nv"), [[edges[0], edges[-1]]]))
    ds["step"].attrs["bounds"] = "step_bounds"
    ds["number"] = ds["number"].astype("int32")
    stamp_cf_coords(
        ds,
        long_names={
            "latitude": "Latitude",
            "longitude": "Longitude",
            "time": "Initialization time",
        },
    )
    ds.attrs.update(
        weather_skills_source=f"iri:{model}",
        source=f"{model} via the IRI Data Library ({IRI}) or its Zarr mirror ({MIRROR})",
    )
    apply_write_encoding(ds, fills={variable: np.float32("nan")})
    return ds


if __name__ == "__main__":
    fetch()
