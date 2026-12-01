"""Compactação determinística de eventos, sem rede ou chamadas a modelo."""

from google.adk.apps.base_events_summarizer import BaseEventsSummarizer
from google.adk.events import Event, EventActions
from google.adk.events.event_actions import EventCompaction
from google.genai import types

from .guardrails import _has_injection


class DeterministicSummarizer(BaseEventsSummarizer):
    async def maybe_summarize_events(self, *, events):
        if not events:
            return None
        parts = []
        for event in events:
            for part in event.content.parts or [] if event.content else []:
                if part.text and not part.thought and not _has_injection(part.text):
                    parts.append(part.text)
        summary = "\n".join(parts)[-6000:] or "Sem conteúdo seguro para resumir."
        compacted = EventCompaction(
            start_timestamp=events[0].timestamp,
            end_timestamp=events[-1].timestamp,
            compacted_content=types.Content(role="model", parts=[types.Part(text=summary)]),
        )
        return Event(author="user", invocation_id=Event.new_id(),
                     actions=EventActions(compaction=compacted))
