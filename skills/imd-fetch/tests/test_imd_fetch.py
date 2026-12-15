"""Correctness tests for imd-fetch (the GCS store replaced by a small local Zarr)."""

import numpy as np
import pandas as pd
import pytest
import xarray as xr
from conftest import load_skill, run_skill
from weather_skills_core.provenance import load_history

_LAT = np.arange(6.5, 38.5 + 0.125, 0.25)
_LON = np.arange(66.5, 100.0 + 0.125, 0.25)


@pytest.fixture
def fetch(tmp_path, monkeypatch):
    """The skill's fetch, reading a fake IMD store shaped like the real one (2024-12-30..2025-01-03)."""
    module = load_skill("imd-fetch", "fetch")
    times = pd.date_range("2024-12-30", "2025-01-03", freq="D")
    rain = np.zeros((times.size, _LAT.size, _LON.size), dtype="float32")
    rain[:] = np.arange(times.size, dtype="float32")[:, None, None]
    rain[:, 0, 0] = np.nan  # 6.5N, 66.5E: outside the land mask
    store = xr.Dataset(
        {
            "rainfall": (
                ("time", "lat", "lon"),
                rain,
                {"units": "mm", "cell_methods": "time: sum (interval: 1 day)"},
            )
        },
        coords={"time": times, "lat": _LAT, "lon": _LON},
    )
    path = tmp_path / "imd.zarr"
    store.to_zarr(path)
    monkeypatch.setattr(module, "_STORE", str(path))
    monkeypatch.setattr(module, "_STORAGE_OPTIONS", None)
    return module.fetch


def test_fetch_renames_and_stamps_rates(tmp_path, fetch):
    out = tmp_path / "out.zarr"
    run_skill(fetch, "--start-time", "2024-12-31", "--end-time", "2025-01-02", "-o", str(out))

    ds = xr.open_zarr(out)
    assert set(ds.data_vars) == {"precip"}
    assert [str(t)[:10] for t in ds.time.values] == ["2024-12-31", "2025-01-01", "2025-01-02"]
    p = ds["precip"]
    assert p.dims == ("time", "latitude", "longitude")
    assert p.dtype == "float32"
    assert p.attrs["units"] == "mm day-1"
    assert p.attrs["standard_name"] == "lwe_precipitation_rate"
    assert p.attrs["data_interval"] == "1 day"
    assert "sum" not in p.attrs.get("cell_methods", "")
    assert ds.latitude.size == _LAT.size and ds.longitude.size == _LON.size
    np.testing.assert_allclose(p.isel(latitude=60, longitude=60).values, [1.0, 2.0, 3.0])
    assert np.isnan(p.isel(latitude=0, longitude=0).values).all()
    assert ds.attrs["weather_skills_source"] == "imd"
    assert load_history(out)[-1]["skill"] == "imd-fetch"


def test_bbox_subsets_grid(tmp_path, fetch):
    out = tmp_path / "out.zarr"
    run_skill(
        fetch,
        "--start-time",
        "2025-01-01",
        "--end-time",
        "2025-01-01",
        "--bbox",
        "22/73/16/80",
        "-o",
        str(out),
    )
    ds = xr.open_zarr(out)
    np.testing.assert_allclose(ds.latitude.values[[0, -1]], [16.0, 22.0])
    np.testing.assert_allclose(ds.longitude.values[[0, -1]], [73.0, 80.0])


def test_end_past_archive_keeps_archived_days(tmp_path, fetch, capsys):
    out = tmp_path / "out.zarr"
    run_skill(fetch, "--start-time", "2025-01-02", "--end-time", "2025-01-10", "-o", str(out))
    assert "2025-01-03" in capsys.readouterr().err
    assert xr.open_zarr(out).time.size == 2


def test_range_after_archive_exits_1(tmp_path, fetch):
    with pytest.raises(SystemExit) as exc:
        run_skill(
            fetch,
            "--start-time",
            "2026-01-01",
            "--end-time",
            "2026-01-31",
            "-o",
            str(tmp_path / "o.zarr"),
        )
    assert exc.value.code == 1


def test_bbox_outside_india_exits_1(tmp_path, fetch):
    with pytest.raises(SystemExit) as exc:
        run_skill(
            fetch,
            "--start-time",
            "2025-01-01",
            "--end-time",
            "2025-01-01",
            "--bbox",
            "5/0/-5/10",
            "-o",
            str(tmp_path / "o.zarr"),
        )
    assert exc.value.code == 1


def test_start_before_1901_exits_2(tmp_path, fetch):
    with pytest.raises(SystemExit) as exc:
        run_skill(
            fetch,
            "--start-time",
            "1900-12-31",
            "--end-time",
            "1901-01-02",
            "-o",
            str(tmp_path / "o.zarr"),
        )
    assert exc.value.code == 2


def test_probe_latest_prints_last_day(capsys, fetch):
    run_skill(fetch, "--probe-latest")
    assert capsys.readouterr().out.strip() == "2025-01-03"
