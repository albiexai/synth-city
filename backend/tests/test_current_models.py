"""#2782: the current models are priced, have a context window, and stay that way."""
import pytest

from app.services.context_service import MODEL_CONTEXT_LIMITS, get_context_limit
from app.services.pricing_service import PricingService
from app.services.providers.launch_contract import MODEL_EXAMPLES

CLASSES = ("input", "output", "cache_creation", "cache_read")
# USD per million tokens, in the order of CLASSES, as the providers published them on 2026-12-24.
PRICES = {
    "claude-opus-5-6": (4, 20, 5, 0.20),
    "claude-sonnet-5-6": (2, 10, 2.50, 0.10),
    "claude-fable-5-2": (8, 40, 10, 0.20),
    "claude-fable-5-1": (10, 50, 12.50, 0.25),
    "claude-haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "gpt-6.3-astra": (8, 40, None, 0.40),
}


def _per_million(price, suffix=""):
    return tuple(price[name + suffix] * 1_000_000 if name + suffix in price else None for name in CLASSES)


def test_current_models_have_exact_prices():
    pricing = PricingService()
    for model, expected in PRICES.items():
        assert _per_million(pricing.dated_price(model)) == pytest.approx(expected), model
    long_haiku = pricing.dated_price("claude-haiku-5-5")["long_prompt"]
    assert long_haiku["above"] == 100_000
    assert _per_million(long_haiku) == pytest.approx((0.50, 2.50, 0.625, 0.05))
    long_astra = _per_million(pricing.dated_price("gpt-6.3-astra"), "_above_272k")
    assert long_astra == pytest.approx((16, 60, None, 0.80))


def test_newer_version_never_takes_an_older_price():
    pricing = PricingService()
    for newer in ("claude-opus-5-7", "claude-opus-5-7-20270101", "us.anthropic.claude-opus-5-7-v1:0",
                  "claude-sonnet-5-9", "claude-fable-5-3", "gpt-6.3-astra-2", "claude-opus"):
        assert pricing.get_model_pricing(newer) is None, newer
    opus_5 = PricingService.MODEL_PRICING["claude-opus-5"]
    for form in ("claude-opus-5-20260724", "anthropic/claude-opus-5", "us.anthropic.claude-opus-5-v1:0",
                 "bedrock/global.anthropic.claude-opus-5-20260724-v1:0", "claude-opus-5@20260724",
                 "claude-opus-5[1m]", "opus-5"):
        assert pricing.get_model_pricing(form) == opus_5, form
    # An id the table holds only with its date still matches without it, and with another date.
    sonnet_4 = PricingService.MODEL_PRICING["claude-sonnet-4-20250514"]
    for form in ("claude-sonnet-4", "claude-sonnet-4-20250601"):
        assert pricing.get_model_pricing(form) == sonnet_4, form


# The prompt is mostly cache reads and writes: they count toward the model's threshold.
@pytest.mark.parametrize(("model", "tokens", "rates"), [
    ("claude-haiku-5-5", (10_000, 1_000, 30_000, 60_000), (0.10, 0.50, 0.125, 0.01)),
    ("claude-haiku-5-5", (10_000, 1_000, 30_000, 60_001), (0.50, 2.50, 0.625, 0.05)),
    ("gpt-6.3-astra", (10_000, 1_000, 0, 262_000), (8, 40, 0, 0.40)),
    ("gpt-6.3-astra", (10_000, 1_000, 0, 262_001), (16, 60, 0, 0.80)),
], ids=["haiku_at_100000", "haiku_over_100000", "astra_at_272000", "astra_over_272000"])
def test_a_long_prompt_prices_the_whole_request(model, tokens, rates):
    cost = PricingService().calculate_cost(*tokens, model=model)
    assert cost == pytest.approx(sum(count * rate for count, rate in zip(tokens, rates)) / 1_000_000)


def test_current_claude_models_have_a_one_million_window():
    for model in ("claude-opus-5-6", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2", "claude-fable-5",
                  "claude-opus-5", "claude-opus-5-5", "us.anthropic.claude-opus-5-6-v1:0"):
        assert get_context_limit(model) == 1_000_000, model


def test_every_suggested_model_is_priced_and_has_a_window():
    suggested = [example["value"] for provider in ("claude-code", "codex-cli") for example in MODEL_EXAMPLES[provider]]
    models = [model for model in suggested if not model.startswith(("arn:", "openai."))]  # not the ARN or the gateway
    assert models
    pricing = PricingService()
    assert [model for model in models if pricing.dated_price(model) is None] == []
    assert [model for model in models if model.startswith("claude-")
            and not any(model.startswith(key) for key in MODEL_CONTEXT_LIMITS)] == []
