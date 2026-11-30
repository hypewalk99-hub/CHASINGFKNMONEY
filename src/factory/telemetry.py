"""Exportação opcional de rastros OpenTelemetry para o Phoenix."""

import os
from threading import Lock
from urllib.parse import urlsplit, urlunsplit

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_lock = Lock()
_configured_endpoint: str | None = None


def configure_phoenix() -> bool:
    """Ativa exportação OTLP/HTTP quando o endpoint for configurado."""
    global _configured_endpoint
    endpoint = os.getenv("PHOENIX_COLLECTOR_ENDPOINT", "").strip()
    if not endpoint:
        return False

    parts = urlsplit(endpoint)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        raise ValueError("PHOENIX_COLLECTOR_ENDPOINT deve ser uma URL HTTP(S).")
    path = parts.path.rstrip("/")
    if not path.endswith("/v1/traces"):
        path += "/v1/traces"
    exporter_endpoint = urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    with _lock:
        if _configured_endpoint == exporter_endpoint:
            return True
        if _configured_endpoint is not None:
            raise RuntimeError("O endpoint Phoenix já foi configurado neste processo.")
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError as error:
            raise RuntimeError(
                'Instale as dependências opcionais de telemetria com "pip install .[telemetry]".'
            ) from error

        provider = trace.get_tracer_provider()
        if isinstance(provider, trace.ProxyTracerProvider):
            provider = TracerProvider(
                resource=Resource.create({"service.name": "chasingfknmoney-factory"})
            )
            trace.set_tracer_provider(provider)
        if not isinstance(provider, TracerProvider):
            raise RuntimeError("O provedor OpenTelemetry instalado não permite adicionar exportadores.")
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=exporter_endpoint))
        )
        _configured_endpoint = exporter_endpoint
    return True
