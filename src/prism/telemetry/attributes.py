"""Span attribute names and values shared by request and attempt spans.

Token counts use the OpenTelemetry GenAI names so trace tools can read them.
Prompts and completions are never recorded.
"""

from __future__ import annotations

from decimal import Decimal

from opentelemetry.util.types import AttributeValue

from prism.core.types import Usage

INPUT_TOKENS = "gen_ai.usage.input_tokens"
OUTPUT_TOKENS = "gen_ai.usage.output_tokens"
COST_USD = "prism.cost_usd"


def usage_attributes(usage: Usage | None, cost_usd: Decimal | None) -> dict[str, AttributeValue]:
    """Token counts and cost, or nothing when the provider reported no usage."""
    attributes: dict[str, AttributeValue] = {}
    if usage is not None:
        attributes[INPUT_TOKENS] = usage.prompt_tokens
        attributes[OUTPUT_TOKENS] = usage.completion_tokens
    if cost_usd is not None:
        # Spans only carry floats. The exact Decimal is in the usage record.
        attributes[COST_USD] = float(cost_usd)
    return attributes
