# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at http://mozilla.org/MPL/2.0/.

import json
import math
import os
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path

import requests
import taskcluster

QUERY_ID = 133427
SECRET_NAME = "project/releng/fxci-config/worker-pool-rates"


def snapshot(rows, published_at):
    if not isinstance(rows, list) or not rows:
        raise ValueError("STMO returned no worker pool rates")

    first = rows[0]
    start, end = first["period_start"], first["period_end"]
    if date.fromisoformat(start) > date.fromisoformat(end):
        raise ValueError("STMO returned an invalid billing window")

    rates = {}
    for row in rows:
        if (row["period_start"], row["period_end"]) != (start, end):
            raise ValueError("STMO returned multiple billing windows")

        pool = row["worker_pool"]
        rate = row["usd_per_hour"]
        if not isinstance(pool, str) or not re.fullmatch(
            r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+", pool
        ):
            raise ValueError("STMO returned an invalid worker pool ID")
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0:
            raise ValueError(f"STMO returned an invalid rate for {pool}")
        if rates.setdefault(pool, rate) != rate:
            raise ValueError(f"STMO returned conflicting rates for {pool}")

    return {
        "schema_version": 1,
        "source_query_id": QUERY_ID,
        "period_start": start,
        "period_end": end,
        "published_at": published_at,
        "rates_usd_per_hour": rates,
    }


def publish(output):
    secrets = taskcluster.Secrets({"rootUrl": os.environ["TASKCLUSTER_PROXY_URL"]})
    key = secrets.get(SECRET_NAME)["secret"]["api_key"]
    if not isinstance(key, str) or not key:
        raise ValueError("The STMO query key is missing or invalid")
    try:
        response = requests.get(
            f"https://sql.telemetry.mozilla.org/api/queries/{QUERY_ID}/results.json",
            params={"api_key": key},
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise RuntimeError(f"Failed to fetch cached STMO query {QUERY_ID}") from None
    if response.status_code != 200:
        raise RuntimeError(
            f"STMO query {QUERY_ID} returned HTTP {response.status_code}"
        )

    rows = response.json()["query_result"]["data"]["rows"]
    data = snapshot(rows, datetime.now(UTC).isoformat(timespec="seconds"))
    output.write_text(
        json.dumps(data, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    print(f"Exported rates for {len(data['rates_usd_per_hour'])} worker pools")


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
