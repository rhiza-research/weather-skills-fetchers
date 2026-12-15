"""Correctness tests for seasonal-fetch (IRI and the mirror stubbed)."""

from unittest.mock import patch

import numpy as np
import pytest
import xarray as xr
from conftest import load_skill, run_skill
from weather_skills_core.provenance import load_history


@pytest.fixture(scope="module")
def mod():
    return load_skill("seasonal-fetch", "fetch")


@pytest.fixture(scope="module")
def fetch(mod):
    return mod.fetch


def _iri(var, first, last, units, members=3, offset=0.0):
    """An IRI stream: monthly inits first..last (YYYY-MM), 6 leads; each value is its lead (+ offset)."""
    months = np.arange(np.datetime64(first, "M"), np.datetime64(last, "M") + 1)
    s = (months - np.datetime64("1960-01", "M")).astype(float)
    lead = np.array([0.5, 1.5, 2.5, 3.5, 4.5, 5.5])
    lat, lon = np.array([-2.0, -1.0, 0.0, 1.0, 2.0]), np.array([0.0, 1.0, 2.0, 357.0, 358.0, 359.0])
    data = np.broadcast_to(
        lead[None, :, None, None, None] + offset, (len(s), 6, members, 5, 6)
    ).astype("float32")
    return xr.Dataset(
        {var: (("S", "L", "M", "Y", "X"), data.copy(), {"units": units})},
        coords={
            "S": ("S", s, {"units": "months since 1960-01-01", "calendar": "360"}),
            "L": lead,
            "M": np.arange(1, members + 1),
            "Y": lat,
            "X": lon,
        },
    )


def _opener(iri, mirror=None):
    """open_dataset stand-in: IRI URLs get ``iri[stream]``, mirror URLs ``mirror[stream]`` or not found."""

    def open_dataset(url, *args, **kwargs):
        table = mirror if url.endswith(".zarr") else iri
        for key, ds in (table or {}).items():
            if key in url:
                return ds
        raise FileNotFoundError(url)

    return open_dataset


def _run(fetch, out, *args):
    run_skill(fetch, *args, "-o", str(out))
    return xr.open_zarr(out, consolidated=True)


def test_forecast_is_the_season_mean_of_its_leads(tmp_path, fetch):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    with patch("xarray.open_dataset", side_effect=_opener(iri)):
        ds = _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2026-12-01",
            "--target",
            "MAM",
            "--bbox",
            "2/-2/-2/2",
        )
    da = ds["precip"]
    assert (
        da.dims == ("step", "number", "latitude", "longitude")
        and str(ds["time"].values)[:10] == "2026-12-01"
    )
    np.testing.assert_allclose(da.values, 4.5)  # leads 3.5, 4.5, 5.5: March to May from December
    assert (
        da.attrs["units"] == "mm day-1"
        and da.attrs["target_season"] == "MAM"
        and da.attrs["init_month"] == 12
    )
    assert ds["step"].values[0] == np.timedelta64(90, "D")
    assert (
        ds["step_bounds"].values[0] == np.array([90, 182], dtype="timedelta64[D]")
    ).all()  # 1 Mar to 1 Jun
    assert list(ds["longitude"].values) == [-2.0, -1.0, 0.0, 1.0, 2.0]
    assert ds.attrs["weather_skills_source"] == "iri:ccsm4"
    assert load_history(tmp_path / "fc.zarr")[-1]["skill"] == "seasonal-fetch"


def test_hindcast_takes_the_init_month_of_each_year_from_mirror_then_iri(tmp_path, fetch):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    mirror = {"CCSM4": _iri("prec", "1982-01", "1994-12", "mm/day", offset=1000.0)}
    with patch("xarray.open_dataset", side_effect=_opener(iri, mirror)):
        ds = _run(
            fetch,
            tmp_path / "hc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2026-12-01",
            "--target",
            "MAM",
            "--hindcast",
            "1993",
            "1996",
            "--bbox",
            "2/-2/-2/2",
        )
    da = ds["precip"]
    assert da.dims == ("time", "step", "number", "latitude", "longitude")
    assert [str(t)[:7] for t in ds["time"].values] == ["1993-12", "1994-12", "1995-12", "1996-12"]
    np.testing.assert_allclose(da.isel(time=[0, 1]).values, 1004.5)  # in the mirror
    np.testing.assert_allclose(da.isel(time=[2, 3]).values, 4.5)  # only at IRI


def test_box_outside_the_mirror_reads_iri(tmp_path, fetch):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    mirror = {"CCSM4": _iri("prec", "1982-01", "2026-11", "mm/day", offset=1000.0)}
    with patch("xarray.open_dataset", side_effect=_opener(iri, mirror)):
        ds = _run(
            fetch,
            tmp_path / "hc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2025-12-01",
            "--target",
            "MAM",
            "--bbox",
            "60/-2/-2/2",
        )
    np.testing.assert_allclose(ds["precip"].values, 4.5)


def test_c3s_rate_is_converted_and_streams_are_searched_in_order(tmp_path, fetch):
    iri = {
        "SEAS51/.hindcast": _iri("prcp", "1981-01", "2016-12", "m s-1"),
        "SEAS51/.forecast": _iri("prcp", "2022-11", "2026-12", "m s-1", members=5),
    }
    with patch("xarray.open_dataset", side_effect=_opener(iri)):
        ds = _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "ecmwf-seas51",
            "--date",
            "2026-12-01",
            "--target",
            "MAM",
            "--bbox",
            "2/-2/-2/2",
        )
    assert ds.sizes["number"] == 5
    np.testing.assert_allclose(ds["precip"].values, 4.5 * 86_400_000, rtol=1e-5)


def test_hindcast_across_streams_with_different_ensemble_sizes_is_refused(tmp_path, fetch, capsys):
    iri = {
        "SEAS51/.hindcast": _iri("prcp", "1981-01", "2016-12", "m s-1"),
        "SEAS51/.forecast": _iri("prcp", "2017-01", "2026-12", "m s-1", members=5),
    }
    with patch("xarray.open_dataset", side_effect=_opener(iri)), pytest.raises(SystemExit):
        _run(
            fetch,
            tmp_path / "hc.zarr",
            "--model",
            "ecmwf-seas51",
            "--date",
            "2025-12-01",
            "--target",
            "MAM",
            "--hindcast",
            "2015",
            "2018",
            "--bbox",
            "2/-2/-2/2",
        )
    assert "different ensemble sizes [3, 5]" in capsys.readouterr().err


def test_season_beyond_the_last_lead_is_refused(tmp_path, fetch, capsys):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    with patch("xarray.open_dataset", side_effect=_opener(iri)), pytest.raises(SystemExit):
        _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2026-11-01",
            "--target",
            "MAM",
            "--bbox",
            "2/-2/-2/2",
        )
    assert "reach 6 months ahead; MAM from a November start needs 7" in capsys.readouterr().err


def test_missing_init_names_the_latest_one(tmp_path, fetch, capsys):
    iri = {
        "SPEAR/.HINDCAST": _iri("prec", "1991-01", "2020-12", "mm/day"),
        "SPEAR/.FORECAST": _iri("prec", "2021-01", "2026-10", "mm/day"),
    }
    with patch("xarray.open_dataset", side_effect=_opener(iri)), pytest.raises(SystemExit):
        _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "spear",
            "--date",
            "2026-12-01",
            "--target",
            "MAM",
            "--bbox",
            "2/-2/-2/2",
        )
    assert "latest init at IRI is 2026-10" in capsys.readouterr().err


def test_mirror_store_follows_the_iri_path(mod):
    assert mod.mirror_url("SOURCES/.Models/.NMME/.COLA-RSMAS-CCSM4/.MONTHLY", "prec") == (
        f"{mod.MIRROR}/Models/NMME/COLA-RSMAS-CCSM4/MONTHLY/prec.zarr"
    )
