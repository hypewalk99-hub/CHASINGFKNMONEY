"""Contrato de chamadas estruturadas ao proxy local, sem acesso à rede."""

import json

import pytest
from google.adk.models import LlmResponse
from google.genai import types

from factory import estudioso
from factory.llm import FAST_MODEL, TRIAGE_MODEL


@pytest.mark.asyncio
async def test_local_models_receive_expected_schemas_and_no_streaming(monkeypatch):
    observed = []

    class FakeModel:
        def __init__(self, alias):
            self.alias = alias

        async def generate_content_async(self, request, *, stream):
            observed.append((self.alias, request.config.response_schema, stream))
            answer = {"target_partner": "coder"}
            if self.alias == FAST_MODEL:
                answer.update(
                    hypothesis="Hipótese verificável",
                    evidence_url="https://example.org/release",
                    concrete_change="Adicionar um teste",
                    expected_metric_gain="Aumentar a taxa de sucesso",
                )
            yield LlmResponse(content=types.Content(
                role="model", parts=[types.Part(text=json.dumps(answer))],
            ))

    monkeypatch.setattr(estudioso, "create_model", FakeModel)
    assert (await estudioso._model_call(TRIAGE_MODEL, "Documento seguro"))["target_partner"] == "coder"
    assert (await estudioso._model_call(FAST_MODEL, "Documento seguro"))["evidence_url"] == "https://example.org/release"
    assert observed == [
        (TRIAGE_MODEL, estudioso._Classification, False),
        (FAST_MODEL, estudioso.StudyNote, False),
    ]
