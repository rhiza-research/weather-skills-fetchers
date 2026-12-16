"""Correctness tests for ndvi-fetch, reading small local HDF5 files laid out like the CDR's."""

from datetime import date

import fsspec
import h5py
import numpy as np
import pytest
import xarray as xr
from conftest import load_skill, run_skill
from weather_skills_core.provenance import load_history

# A 5° grid (36 x 72) in 12 x 24 NDVI chunks: same layout as the real 0.05° files, 10,000x smaller.
_NY, _NX, _RES = 36, 72, 5.0


def _write(path, ndvi, qa):
    """One CDR-like file: NDVI int16 shuffle+gzip chunks, QA contiguous int16."""
    with h5py.File(path, "w") as h:
        h.create_dataset(
            "NDVI", data=ndvi[None], chunks=(1, 12, 24), shuffle=True, compression="gzip"
        )
        h.create_dataset("QA", data=qa.astype("<u2").view("<i2")[None])


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Patch the skill onto a local archive; returns (fetch, {day: key}, write(day, sensor, ndvi, qa))."""
    module = load_skill("ndvi-fetch", "fetch")
    keys = {}

    def write(day, sensor, ndvi, qa):
        name = {
            "VIIRS": "VIIRS-Land_v001_JP113C1_NOAA-20",
            "AVHRR": "AVHRR-Land_v005_AVH13C1_NOAA-14",
        }
        key = f"data/{day.year}/{name[sensor]}_{day:%Y%m%d}_c20990101000000.nc"
        (tmp_path / "data" / str(day.year)).mkdir(parents=True, exist_ok=True)
        _write(tmp_path / key, ndvi, qa)
        keys[day] = key

    local = fsspec.filesystem("file")
    monkeypatch.setattr(module, "_BASE", f"{tmp_path}/")
    monkeypatch.setattr(module, "_NY", _NY)
    monkeypatch.setattr(module, "_NX", _NX)
    monkeypatch.setattr(module, "_RES", _RES)
    monkeypatch.setattr(
        module, "_keys", lambda year: {d: k for d, k in keys.items() if d.year == year}
    )
    monkeypatch.setattr(fsspec, "filesystem", lambda protocol, **kw: local)
    return module.fetch, keys, write


def _grid(fill):
    return np.full((_NY, _NX), fill, dtype="int16")


def test_reads_box_across_chunks_and_maps_viirs_quality(tmp_path, archive):
    fetch, _, write = archive
    ndvi = (np.arange(_NY * _NX) % 9000).reshape(_NY, _NX).astype("int16")
    ndvi[10, 30] = -9999  # fill -> NaN
    qa = np.zeros((_NY, _NX), "uint16")
    qa[11, 30] = 1  # probably clear
    qa[11, 31] = 2  # probably cloudy
    qa[12, 30] = 4  # shadow
    qa[12, 31] = 32768  # snow/ice: the sign bit of the stored int16
    qa[13, 30] = 24  # sea water, overrides the rest
    write(date(2025, 3, 1), "VIIRS", ndvi, qa)
    out = tmp_path / "out.zarr"
    # rows 10..21 and cols 28..48: crosses the chunk edges at row 12 and col 48
    run_skill(
        fetch,
        "--start-time",
        "2025-03-01",
        "--end-time",
        "2025-03-01",
        "--bbox",
        "40/-40/-20/65",
        "-o",
        str(out),
    )

    ds = xr.open_zarr(out)
    assert ds.latitude.values[0] < ds.latitude.values[-1]
    np.testing.assert_allclose(ds.latitude.values[[0, -1]], [-17.5, 37.5])
    np.testing.assert_allclose(ds.longitude.values[[0, -1]], [-37.5, 62.5])
    pick = ds.isel(time=0).sel(latitude=90 - 5 * 10.5, method="nearest")
    assert np.isnan(pick.ndvi.sel(longitude=-180 + 5 * 30.5).values)
    np.testing.assert_allclose(
        ds.ndvi.isel(time=0).sel(latitude=90 - 5 * 20.5, longitude=-180 + 5 * 40.5).values,
        ((20 * _NX + 40) % 9000) * 1e-4,
        rtol=1e-6,
    )
    q = ds.ndvi_quality.isel(time=0)
    at = lambda r, c: int(q.sel(latitude=90 - 5 * (r + 0.5), longitude=-180 + 5 * (c + 0.5)))  # noqa: E731
    assert [at(11, 30), at(11, 31), at(12, 30), at(12, 31), at(13, 30), at(14, 30)] == [
        1,
        2,
        2,
        3,
        4,
        0,
    ]
    assert ds.ndvi_quality.attrs["flag_meanings"].split()[3] == "snow_or_ice"
    assert ds.ndvi.attrs["units"] == "1" and ds.ndvi.attrs["data_interval"] == "1 day"
    assert ds.platform.values.tolist() == ["NOAA-20"]
    assert ds.attrs["weather_skills_source"] == "noaa-cdr-ndvi"
    assert load_history(out)[-1]["skill"] == "ndvi-fetch"


def test_avhrr_quality_bits(tmp_path, archive):
    fetch, _, write = archive
    qa = np.zeros((_NY, _NX), "uint16")
    qa[0, 0], qa[0, 1], qa[0, 2], qa[0, 3] = 2, 4, 8, 64  # cloudy, shadow, water, night
    write(date(1999, 6, 1), "AVHRR", _grid(5000), qa)
    out = tmp_path / "out.zarr"
    run_skill(fetch, "--start-time", "1999-06-01", "--end-time", "1999-06-01", "-o", str(out))
    q = xr.open_zarr(out).ndvi_quality.isel(time=0, latitude=-1).values
    assert q[:5].tolist() == [2, 2, 4, 0, 0]


def test_missing_day_is_absent(tmp_path, archive, capsys):
    fetch, _, write = archive
    for d in (1, 3):
        write(date(2025, 1, d), "VIIRS", _grid(d * 1000), np.zeros((_NY, _NX), "uint16"))
    out = tmp_path / "out.zarr"
    run_skill(
        fetch,
        "--start-time",
        "2025-01-01",
        "--end-time",
        "2025-01-03",
        "--bbox",
        "10/0/0/10",
        "-o",
        str(out),
    )
    assert "2025-01-02" in capsys.readouterr().err
    ds = xr.open_zarr(out)
    assert [str(t)[:10] for t in ds.time.values] == ["2025-01-01", "2025-01-03"]
    np.testing.assert_allclose(ds.ndvi.mean(["latitude", "longitude"]).values, [0.1, 0.3])


def test_bbox_across_antimeridian(tmp_path, archive):
    fetch, _, write = archive
    ndvi = np.tile(np.arange(_NX, dtype="int16"), (_NY, 1))  # value = column index
    write(date(2025, 1, 1), "VIIRS", ndvi, np.zeros((_NY, _NX), "uint16"))
    out = tmp_path / "out.zarr"
    run_skill(
        fetch,
        "--start-time",
        "2025-01-01",
        "--end-time",
        "2025-01-01",
        "--bbox",
        "10/170/-10/-170",
        "-o",
        str(out),
    )
    ds = xr.open_zarr(out)
    np.testing.assert_allclose(ds.longitude.values, [-177.5, -172.5, 172.5, 177.5])
    np.testing.assert_allclose(
        ds.ndvi.isel(time=0, latitude=0).values, np.array([0, 1, 70, 71]) * 1e-4
    )


def test_no_day_exits_1(tmp_path, archive):
    fetch, _, _ = archive
    with pytest.raises(SystemExit) as exc:
        run_skill(
            fetch,
            "--start-time",
            "2025-01-01",
            "--end-time",
            "2025-01-02",
            "-o",
            str(tmp_path / "o.zarr"),
        )
    assert exc.value.code == 1


def test_start_before_archive_exits_2(tmp_path, archive):
    fetch, _, _ = archive
    with pytest.raises(SystemExit) as exc:
        run_skill(
            fetch,
            "--start-time",
            "1981-06-23",
            "--end-time",
            "1981-06-30",
            "-o",
            str(tmp_path / "o.zarr"),
        )
    assert exc.value.code == 2


def test_probe_latest_prints_newest_day(archive, capsys, monkeypatch):
    fetch, _, write = archive
    from datetime import datetime

    this_year = datetime.now().year
    write(date(this_year - 1, 12, 30), "VIIRS", _grid(0), np.zeros((_NY, _NX), "uint16"))
    run_skill(fetch, "--probe-latest")
    assert capsys.readouterr().out.strip() == f"{this_year - 1}-12-30"
