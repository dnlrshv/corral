"""Publish one locally retained collection batch to the quota aggregator."""

import json
import os
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request

from corral.quota.collectors.transport import MAX_RESPONSE_BYTES, direct_opener, usable_bearer
from corral.quota.config import AggregatorConfig
from corral.quota.endpoint import aggregator_url
from corral.quota.schema import QuotaError, fields, load_json
from corral.quota.wire import MAX_BATCH, MAX_BODY, PREFIX

PUSH_TIMEOUT = 10


def push_observations(config: AggregatorConfig, rows: list[dict]) -> None:
    if config.url is None:
        raise QuotaError("push_url_not_configured")
    url = aggregator_url(config.url)
    token = os.environ.get(config.push_token_env) if config.push_token_env else None
    if not usable_bearer(token):
        raise QuotaError("push_token_missing_or_invalid")
    if len(rows) > MAX_BATCH:
        raise QuotaError("push_batch_too_large")
    data = json.dumps(rows, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_BODY:
        raise QuotaError("push_batch_too_large")
    request = Request(url + PREFIX + "/observations", data=data, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
    })
    try:
        with direct_opener(tls=url.startswith("https:")).open(request, timeout=PUSH_TIMEOUT) as response:
            if response.headers.get_content_type() != "application/json":
                raise QuotaError("push_invalid_response")
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        with exc:
            if 300 <= exc.code < 400:
                code = "push_redirect_refused"
            elif exc.code in (401, 403):
                code = "push_unauthorized"
            elif exc.code == 413:
                code = "push_batch_too_large"
            else:
                code = "push_http_error"
            raise QuotaError(code) from None
    except (TimeoutError, URLError) as exc:
        timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
        raise QuotaError("push_timeout" if timed_out else "push_unavailable") from None
    except (OSError, HTTPException):
        raise QuotaError("push_unavailable") from None

    try:
        result = fields(load_json(raw, limit=MAX_RESPONSE_BYTES), {"accepted", "duplicates", "rejected"})
        accepted, duplicates, rejected = (result[k] for k in ("accepted", "duplicates", "rejected"))
        if (type(accepted) is not int or type(duplicates) is not int or accepted < 0 or duplicates < 0
                or not isinstance(rejected, list) or accepted + duplicates + len(rejected) != len(rows)):
            raise QuotaError("invalid push receipt")
    except QuotaError:
        raise QuotaError("push_invalid_response") from None
    if rejected:
        raise QuotaError("push_rejected")
