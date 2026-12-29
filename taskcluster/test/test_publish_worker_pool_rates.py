# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import importlib.util
import json
from pathlib import Path

import pytest
import responses

spec = importlib.util.spec_from_file_location(
    "publish_worker_pool_rates",
    Path(__file__).resolve().parents[1] / "scripts" / "publish-worker-pool-rates.py",
)
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)

ROW = {
    "worker_pool": "gecko-t/win11-64-25h2",
    "usd_per_hour": 0.12,
    "period_start": "2026-11-03",
    "period_end": "2026-12-02",
}


@responses.activate
def test_publish(tmp_path, monkeypatch, mocker):
    monkeypatch.setenv("TASKCLUSTER_PROXY_URL", "http://taskcluster")
    secrets = mocker.patch.object(publisher.taskcluster, "Secrets")
    secrets.return_value.get.return_value = {"secret": {"api_key": "test-query-key"}}
    responses.get(
        "https://sql.telemetry.mozilla.org/api/queries/133427/results.json",
        match=[responses.matchers.query_param_matcher({"api_key": "test-query-key"})],
        json={
            "query_result": {
                "data": {
                    "rows": [ROW, dict(ROW, worker_pool="gecko-t/free", usd_per_hour=0)]
                }
            }
        },
    )
    output = tmp_path / "worker-pool-rates.json"
    publisher.publish(output)

    secrets.assert_called_once_with({"rootUrl": "http://taskcluster"})
    secrets.return_value.get.assert_called_once_with(publisher.SECRET_NAME)
    data = json.loads(output.read_text())
    assert data.pop("published_at").endswith("+00:00")
    assert data == {
        "schema_version": 1,
        "source_query_id": 133427,
        "period_start": "2026-11-03",
        "period_end": "2026-12-02",
        "rates_usd_per_hour": {"gecko-t/win11-64-25h2": 0.12, "gecko-t/free": 0},
    }


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [dict(ROW, usd_per_hour=True)],
        [dict(ROW, usd_per_hour=-1)],
        [dict(ROW, usd_per_hour=float("nan"))],
        [ROW, dict(ROW, usd_per_hour=0.13)],
        [ROW, dict(ROW, period_end="2026-12-03")],
    ],
)
def test_reject_invalid_snapshot(rows):
    with pytest.raises(ValueError):
        publisher.snapshot(rows, "2026-12-18T08:15:00+00:00")
