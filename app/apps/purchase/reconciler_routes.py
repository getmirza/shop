"""Internal metrics for the payment reconciler (Prometheus text format)."""

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse
from fastapi_mongo_base.core.exceptions import BaseHTTPException

from . import reconciler

router = APIRouter(prefix="/reconciler", tags=["reconciler"])


@router.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
async def metrics(request: Request) -> PlainTextResponse:
    """
    Reconciler counters and gauges for Prometheus.

    Only for in-network scrapes: requests relayed by Traefik carry
    ``X-Forwarded-For`` and are refused, so the counts are not public.
    """
    if request.headers.get("x-forwarded-for"):
        raise BaseHTTPException(404, "not_found", "Not Found")
    return PlainTextResponse(
        reconciler.metrics_text(), media_type="text/plain; version=0.0.4"
    )
