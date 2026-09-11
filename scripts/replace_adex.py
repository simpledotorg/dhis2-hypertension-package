#!/usr/bin/env python3
"""Calculate ADEx program indicators and store the results as aggregate data."""

from __future__ import annotations

import argparse
import calendar
import json
import logging
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

from dhis2 import Api
from dhis2.exceptions import RequestException as Dhis2RequestException
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import Timeout as RequestsTimeout


LOG = logging.getLogger("replace_adex")
DEFAULT_MAPPING_ATTRIBUTE = "vudyDP7jUy5"
RETRY_MAX_ATTEMPTS = 5
RETRY_DELAY_SECONDS = 90
RETRYABLE_STATUS_CODES = {408, 425, 429}


class AdexError(RuntimeError):
    """An error that must stop the exchange."""


@dataclass(frozen=True)
class Period:
    analytics: str
    output: str


def shift_month(value: date, months: int) -> date:
    total = value.year * 12 + value.month - 1 + months
    return date(total // 12, total % 12 + 1, 1)


def month_id(value: date) -> str:
    return f"{value.year:04d}{value.month:02d}"


def quarter_id(year: int, quarter: int) -> str:
    return f"{year:04d}Q{quarter}"


def shift_quarter(today: date, offset: int) -> str:
    index = today.year * 4 + (today.month - 1) // 3 + offset
    return quarter_id(index // 4, index % 4 + 1)


def iso_week_id(value: date) -> str:
    iso = value.isocalendar()
    return f"{iso.year:04d}W{iso.week:02d}"


def resolve_period(period: str, today: date) -> list[Period]:
    """Resolve supported DHIS2 relative periods to fixed ISO period IDs."""
    raw = period.strip()
    key = raw.upper()

    # Fixed periods are already safe for both analytics and dataValueSets.
    if re.fullmatch(r"\d{4}(?:\d{2}|Q[1-4]|W\d{2})?", raw, re.IGNORECASE):
        return [Period(raw, raw)]

    current_month = date(today.year, today.month, 1)
    single = {
        "TODAY": today.isoformat(),
        "YESTERDAY": (today - timedelta(days=1)).isoformat(),
        "THIS_WEEK": iso_week_id(today),
        "LAST_WEEK": iso_week_id(today - timedelta(days=7)),
        "THIS_MONTH": month_id(current_month),
        "LAST_MONTH": month_id(shift_month(current_month, -1)),
        "THIS_BIMONTH": f"{today.year:04d}{((today.month - 1) // 2) + 1:02d}B",
        "LAST_BIMONTH": "",  # populated below to handle the year boundary
        "THIS_QUARTER": shift_quarter(today, 0),
        "LAST_QUARTER": shift_quarter(today, -1),
        "THIS_SIX_MONTH": f"{today.year:04d}S{1 if today.month <= 6 else 2}",
        "LAST_SIX_MONTH": (
            f"{today.year - 1:04d}S2" if today.month <= 6 else f"{today.year:04d}S1"
        ),
        "THIS_YEAR": f"{today.year:04d}",
        "LAST_YEAR": f"{today.year - 1:04d}",
    }
    bimonth_index = today.year * 6 + (today.month - 1) // 2 - 1
    single["LAST_BIMONTH"] = f"{bimonth_index // 6:04d}{bimonth_index % 6 + 1:02d}B"
    if key in single:
        fixed = single[key]
        return [Period(fixed, fixed)]

    match = re.fullmatch(
        r"LAST_(\d+)_(DAYS|WEEKS|MONTHS|BIMONTHS|QUARTERS|SIXMONTHS|SIX_MONTHS|YEARS)",
        key,
    )
    if not match:
        raise AdexError(f"Unsupported relative period: {raw}")

    count = int(match.group(1))
    unit = match.group(2)
    if count < 1:
        raise AdexError(f"Invalid relative period count: {raw}")

    fixed: list[str]
    if unit == "DAYS":
        fixed = [(today - timedelta(days=offset)).isoformat() for offset in range(count, 0, -1)]
    elif unit == "MONTHS":
        fixed = [month_id(shift_month(current_month, -offset)) for offset in range(count, 0, -1)]
    elif unit == "QUARTERS":
        fixed = [shift_quarter(today, -offset) for offset in range(count, 0, -1)]
    elif unit == "WEEKS":
        fixed = [iso_week_id(today - timedelta(weeks=offset)) for offset in range(count, 0, -1)]
    elif unit in {"SIXMONTHS", "SIX_MONTHS"}:
        current = today.year * 2 + (0 if today.month <= 6 else 1)
        fixed = [
            f"{index // 2:04d}S{index % 2 + 1}"
            for index in range(current - count, current)
        ]
    elif unit == "YEARS":
        fixed = [f"{today.year - offset:04d}" for offset in range(count, 0, -1)]
    else:
        current = today.year * 6 + (today.month - 1) // 2
        fixed = [
            f"{index // 6:04d}{index % 6 + 1:02d}B"
            for index in range(current - count, current)
        ]
    return [Period(item, item) for item in fixed]


def response_body(response: Any) -> Any:
    try:
        return response.json()
    except (ValueError, AttributeError):
        return getattr(response, "text", str(response))


def print_response(label: str, response: Any) -> None:
    status = getattr(response, "status_code", "unknown")
    body = response_body(response)
    rendered = json.dumps(body, indent=2, ensure_ascii=False) if not isinstance(body, str) else body
    print(f"{label} response (HTTP {status}):\n{rendered}", flush=True)


def checked(response: Any, context: str, *, print_success_response: bool = True) -> Any:
    if print_success_response or not getattr(response, "ok", False):
        print_response(context, response)
    try:
        response.raise_for_status()
    except Exception as exc:
        raise AdexError(f"{context} failed: {exc}") from exc
    return response


def is_transient_request_error(exc: BaseException) -> bool:
    """Return whether a failed HTTP request is transient and retryable."""
    if isinstance(exc, Dhis2RequestException):
        try:
            status_code = int(exc.code)
        except (TypeError, ValueError):
            return False
        return status_code in RETRYABLE_STATUS_CODES or 500 <= status_code < 600
    return isinstance(exc, (RequestsConnectionError, RequestsTimeout))


def request_with_retry(
    operation: Callable[[], Any],
    context: str,
    *,
    max_attempts: int = RETRY_MAX_ATTEMPTS,
    retry_delay_seconds: float = RETRY_DELAY_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Run an idempotent DHIS2 request, retrying transient failures only."""
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as exc:
            if not is_transient_request_error(exc):
                LOG.error("%s failed on attempt %d; not retrying: %s", context, attempt, exc)
                raise
            if attempt == max_attempts:
                LOG.error(
                    "%s failed on final attempt %d/%d; no retries remain: %s",
                    context,
                    attempt,
                    max_attempts,
                    exc,
                )
                raise
            LOG.warning(
                "%s failed on attempt %d/%d: %s; retrying in %.0f seconds",
                context,
                attempt,
                max_attempts,
                exc,
                retry_delay_seconds,
            )
            sleep(retry_delay_seconds)

    raise AssertionError("Request retry loop completed without returning or raising")


def mapping_attribute_uid(request: dict[str, Any]) -> str:
    scheme = request.get("outputIdScheme", "")
    match = re.fullmatch(r"ATTRIBUTE:([A-Za-z0-9]{11})", scheme, re.IGNORECASE)
    return match.group(1) if match else DEFAULT_MAPPING_ATTRIBUTE


def get_program_indicator(api: Api, pi_uid: str, attribute_uid: str) -> tuple[str, str]:
    response = checked(
        api.get(f"programIndicators/{pi_uid}", params={"fields": "name,attributeValues"}),
        f"Program indicator {pi_uid}",
        print_success_response=False,
    )
    data = response.json()
    name = data.get("name") or pi_uid
    print(f"Program indicator: {name}", flush=True)
    for item in data.get("attributeValues") or []:
        if (item.get("attribute") or {}).get("id") == attribute_uid:
            value = str(item.get("value") or "").strip()
            if value:
                print(f"Found mapping to DE {value}", flush=True)
                return name, value
    raise AdexError(f"No mapping exists for PI {name} ({pi_uid}) to a DE")


def analytics_params(pi_uid: str, period: str, ou: str, filters: Iterable[Any]) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [
        ("dimension", f"dx:{pi_uid}"),
        ("dimension", f"ou:{ou}"),
        ("filter", f"pe:{period}"),
    ]
    for item in filters:
        if isinstance(item, str) and item:
            params.append(("filter", item))
        elif isinstance(item, dict):
            dimension = item.get("dimension") or item.get("id")
            values = item.get("items") or item.get("values")
            if dimension and values:
                if isinstance(values, list):
                    values = ";".join(str(value) for value in values)
                params.append(("filter", f"{dimension}:{values}"))
    params.extend([
        ("displayProperty", "NAME"),
        ("skipMeta", "true"),
        ("skipData", "false"),
    ])
    return params


def data_values_from_analytics(
    result: dict[str, Any], pi_uid: str, de_uid: str, period: str
) -> list[dict[str, str]]:
    headers = result.get("headers") or []
    indexes = {header.get("name"): index for index, header in enumerate(headers)}
    missing = {"dx", "ou", "value"} - indexes.keys()
    if missing:
        raise AdexError(f"Analytics response is missing columns: {', '.join(sorted(missing))}")

    values: list[dict[str, str]] = []
    for row_number, row in enumerate(result.get("rows") or [], start=1):
        try:
            row_pi = str(row[indexes["dx"]])
            org_unit = str(row[indexes["ou"]]).strip()
            value = str(row[indexes["value"]]).strip()
        except (IndexError, TypeError) as exc:
            raise AdexError(f"Malformed analytics row {row_number}: {row!r}") from exc
        if row_pi != pi_uid:
            raise AdexError(f"Unexpected PI {row_pi} in analytics response for {pi_uid}")
        if not org_unit:
            raise AdexError(f"Analytics row {row_number} has no organisation unit")
        if value == "":
            continue
        values.append({"dataElement": de_uid, "period": period, "orgUnit": org_unit, "value": value})
    return values


def process(config_path: Path, api: Api, today: date) -> None:
    try:
        config = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AdexError(f"Cannot read ADEx JSON {config_path}: {exc}") from exc

    print(f"Processing file: {config.get('name') or config_path.name}", flush=True)
    requests = (config.get("source") or {}).get("requests")
    if not isinstance(requests, list):
        raise AdexError("The config does not contain source.requests as an array")

    for request in requests:
        request_name = request.get("name") or "Unnamed request"
        print(f"Request: {request_name}", flush=True)
        periods = [resolved for raw in request.get("pe") or [] for resolved in resolve_period(str(raw), today)]
        ous = request.get("ou") or []
        indicators = request.get("dx") or []
        if not periods or not ous or not indicators:
            raise AdexError(f"Request {request_name} must contain dx, pe, and ou values")
        attribute_uid = mapping_attribute_uid(request)

        for pi_uid in indicators:
            pi_name, de_uid = get_program_indicator(api, str(pi_uid), attribute_uid)
            for period in periods:
                for ou in ous:
                    print(f"Processing: {pi_name} - {period.output} - {ou}", flush=True)
                    analytics_context = f"Analytics {pi_name} - {period.output} - {ou}"
                    response = checked(
                        request_with_retry(
                            lambda: api.get(
                                "analytics",
                                params=analytics_params(
                                    str(pi_uid),
                                    period.analytics,
                                    str(ou),
                                    request.get("filters") or [],
                                ),
                            ),
                            analytics_context,
                        ),
                        analytics_context,
                        print_success_response=False,
                    )
                    values = data_values_from_analytics(response.json(), str(pi_uid), de_uid, period.output)
                    print(f"Analytics calculation successful: {len(values)} data value(s)", flush=True)
                    if not values:
                        print("No values to post.", flush=True)
                        continue
                    import_context = f"dataValueSets {pi_name} - {period.output} - {ou}"
                    post_response = checked(
                        request_with_retry(
                            lambda: api.post("dataValueSets", json={"dataValues": values}),
                            import_context,
                        ),
                        import_context,
                    )
                    print(f"Data import successful: {len(values)} data value(s)", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="Path to the aggregate data exchange JSON file")
    parser.add_argument("--url", required=True, help="DHIS2 base URL")
    parser.add_argument("--user", required=True, help="DHIS2 username")
    parser.add_argument("--password", required=True, help="DHIS2 password")
    parser.add_argument("--log-file", type=Path, default=Path("replace_adex.log"))
    return parser.parse_args()


def configure_logging(path: Path) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(path, encoding="utf-8")],
    )


def main() -> int:
    args = parse_args()
    configure_logging(args.log_file)
    try:
        api = Api(args.url.rstrip("/"), args.user, args.password)
        process(args.config, api, date.today())
        print("All exchanges completed successfully.", flush=True)
        return 0
    except Exception as exc:
        LOG.exception("ADEx replacement stopped: %s", exc)
        print(f"ERROR: {exc}\nSee error log: {args.log_file.resolve()}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
