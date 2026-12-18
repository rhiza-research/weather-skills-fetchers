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


def _mirror(var, first, last, units, members=3, offset=0.0):
    """The same stream as the mirror stores it: S as days since 1960-01-01, at each month's first day."""
    ds = _iri(var, first, last, units, members, offset)
    days = np.arange(np.datetime64(first, "M"), np.datetime64(last, "M") + 1).astype(
        "datetime64[D]"
    )
    s = (days - np.datetime64("1960-01-01")).astype(float)
    return ds.assign_coords(S=("S", s, {"units": "days since 1960-01-01", "calendar": "standard"}))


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
    mirror = {"CCSM4": _mirror("prec", "1982-01", "1994-12", "mm/day", offset=1000.0)}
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
    mirror = {"CCSM4": _mirror("prec", "1982-01", "2026-11", "mm/day", offset=1000.0)}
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


def _err(fetch, tmp_path, capsys, iri, *args, mirror=None):
    with (
        patch("xarray.open_dataset", side_effect=_opener(iri, mirror)),
        pytest.raises(SystemExit) as exit_info,
    ):
        run_skill(fetch, *args, "-o", str(tmp_path / "x.zarr"))
    return exit_info.value.code, capsys.readouterr().err


CCSM4 = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}


def test_box_across_the_dateline_reads_iri_not_the_cropped_mirror(tmp_path, fetch):
    mirror = {"CCSM4": _mirror("prec", "1982-01", "2026-12", "mm/day", offset=1000.0)}
    with patch("xarray.open_dataset", side_effect=_opener(CCSM4, mirror)):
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
            "2/1/-2/-2",
        )
    np.testing.assert_allclose(ds["precip"].values, 4.5)


def test_season_across_new_year_takes_its_leads_and_bounds(tmp_path, fetch):
    with patch("xarray.open_dataset", side_effect=_opener(CCSM4)):
        ds = _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2026-11-01",
            "--target",
            "DJF",
        )
    np.testing.assert_allclose(ds["precip"].values, 2.5)  # leads 1.5, 2.5, 3.5
    assert (
        ds["step_bounds"].values[0] == np.array([30, 120], dtype="timedelta64[D]")
    ).all()  # 1 Dec to 1 Mar
    assert ds.sizes["latitude"] == 5 and ds.sizes["longitude"] == 6  # no --bbox: the whole grid


def test_nmme_temperature_is_converted_and_loses_its_height_dim(tmp_path, fetch):
    tref = _iri("tref", "1982-01", "2026-12", "Kelvin_scale", offset=273.15).expand_dims(
        Z=[2.0], axis=3
    )
    with patch("xarray.open_dataset", side_effect=_opener({"CCSM4": tref})):
        ds = _run(
            fetch,
            tmp_path / "fc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2026-12-01",
            "--target",
            "MAM",
            "-v",
            "t2m",
            "--bbox",
            "2/-2/-2/2",
        )
    assert ds["t2m"].dims == ("step", "number", "latitude", "longitude")
    assert ds["t2m"].attrs["units"] == "degree_Celsius"
    np.testing.assert_allclose(ds["t2m"].values, 4.5, atol=1e-4)


def test_a_missing_lead_leaves_the_cell_missing(tmp_path, fetch):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    iri["CCSM4"]["prec"][-1, 4, :, 2, 2] = np.nan  # April, one cell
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
        )
    v = ds["precip"].isel(step=0, number=0)
    assert np.isnan(v.sel(latitude=0.0, longitude=2.0)) and int(np.isnan(v).sum()) == 1


@pytest.mark.parametrize(
    "args, message",
    [
        (["--date", "2026-12-15", "--target", "MAM"], "first day"),
        (["--date", "2026-12-01", "--target", "MMA"], "consecutive month initials"),
        (
            ["--date", "2026-12-01", "--target", "MAM", "--hindcast", "2000", "1999"],
            "FIRST must not be after LAST",
        ),
    ],
)
def test_bad_requests_are_usage_errors(tmp_path, fetch, capsys, args, message):
    code, err = _err(fetch, tmp_path, capsys, CCSM4, "--model", "ccsm4", *args)
    assert code == 2 and message in err


def test_an_init_iri_lists_without_data_is_an_error(tmp_path, fetch, capsys):
    iri = {"CCSM4": _iri("prec", "1982-01", "2026-12", "mm/day")}
    iri["CCSM4"]["prec"][-13] = np.nan  # December 2025
    code, err = _err(
        fetch,
        tmp_path,
        capsys,
        iri,
        "--model",
        "ccsm4",
        "--date",
        "2025-12-01",
        "--target",
        "MAM",
        "--hindcast",
        "2024",
        "2025",
    )
    assert code == 1 and "no precip data for init(s) 2025-12" in err


def test_an_empty_init_in_the_mirror_is_read_from_iri(tmp_path, fetch):
    mirror = {"CCSM4": _mirror("prec", "1982-01", "2026-11", "mm/day", offset=1000.0)}
    mirror["CCSM4"]["prec"][-12] = np.nan  # December 2025, unwritten
    with patch("xarray.open_dataset", side_effect=_opener(CCSM4, mirror)):
        ds = _run(
            fetch,
            tmp_path / "hc.zarr",
            "--model",
            "ccsm4",
            "--date",
            "2025-12-01",
            "--target",
            "MAM",
            "--hindcast",
            "2024",
            "2025",
            "--bbox",
            "2/-2/-2/2",
        )
    np.testing.assert_allclose(ds["precip"].sel(time="2024-12").values, 1004.5)
    np.testing.assert_allclose(ds["precip"].sel(time="2025-12").values, 4.5)
