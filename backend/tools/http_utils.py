from __future__ import annotations

from typing import Any

import httpx


def parse_json_response(response: httpx.Response, service: str) -> Any:
    try:
        if (
            response.status_code != 200
            or not response.text
            or not response.text.strip()
        ):
            raise RuntimeError(
                f"{service} returned HTTP {response.status_code} or an empty response."
            )
        return response.json()
    except ValueError as exc:
        raise RuntimeError(f"{service} returned invalid JSON.") from exc
