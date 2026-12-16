"""tools/mirror_seasonal_iri.py against a stubbed IRI stream, into a local store."""

import datetime as dt
import importlib.util
import shutil
import types
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import xarray as xr
from test_seasonal_fetch import _iri

TOOL = Path(__file__).resolve().parents[3] / "tools" / "mirror_seasonal_iri.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("mirror_seasonal_iri", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _mirror(tool, tmp_path, monkeypatch, iri, today):
    class Day(dt.date):
        @classmethod
        def today(cls):
            return cls.fromisoformat(today)

    monkeypatch.setattr(tool, "dt", types.SimpleNamespace(date=Day))
    path = tool.F.MODELS["ccsm4"][0][0]
    with patch("xarray.open_dataset", return_value=iri):
        tool.mirror_stream(path, "prec", str(tmp_path), tool.F.MIRROR_BBOX)
    return tool.F.mirror_url(path, "prec").replace(tool.F.MIRROR, str(tmp_path))


def test_mirror_copies_resumes_repairs_and_never_overwrites(tool, tmp_path, monkeypatch):
    iri = _iri("prec", "1982-01", "1983-12", "mm/day")
    # This month's inits stay at IRI.
    store = _mirror(tool, tmp_path, monkeypatch, iri, "1983-01-15")
    ds = xr.open_zarr(store, decode_times=False)
    assert [str(m) for m in tool.F.init_months(ds["S"])[[0, -1]]] == ["1982-01", "1982-12"]
    assert ds["prec"].encoding["chunks"] == (1, 1, 3, 5, 6)

    _mirror(tool, tmp_path, monkeypatch, iri, "1984-01-15")  # resumes: appends 1983
    ds = xr.open_zarr(store, decode_times=False)
    assert ds.sizes["S"] == 24
    np.testing.assert_array_equal(
        ds["prec"].values, iri["prec"].isel(Y=slice(0, 5)).values[:, :, :, :, [3, 4, 5, 0, 1, 2]]
    )

    # A run cut off mid-append leaves chunks unwritten, which read as NaN; the next run copies that batch again.
    hole = ds[["prec"]].isel(S=slice(-3, None)).load() * np.nan
    hole.drop_vars([v for v in hole.variables if "S" not in hole[v].dims]).to_zarr(
        store, region={"S": slice(21, 24)}
    )
    _mirror(tool, tmp_path, monkeypatch, iri, "1984-01-15")
    assert not np.isnan(xr.open_zarr(store, decode_times=False)["prec"].values).any()

    # Init dates that never got written stop the run; nothing is appended or rewritten.
    shutil.rmtree(Path(store) / "S" / "c")
    with pytest.raises(SystemExit, match="rewrite it"):
        _mirror(tool, tmp_path, monkeypatch, iri, "1984-01-15")
    assert xr.open_zarr(store, decode_times=False).sizes["S"] == 24
