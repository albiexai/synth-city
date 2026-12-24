"""Service for model pricing and cost calculation.

Pricing logic adapted from ccusage by ryoppippi
https://github.com/ryoppippi/ccusage
Licensed under MIT
"""
import re
from datetime import date
from typing import Optional


class PricingService:
    """Service for model pricing and cost calculation."""

    # Update the dated price reference when MODEL_PRICING changes so cached usage is recalculated.
    PRICES_AS_OF = date(2026, 12, 24)
    PRICING_VERSION = PRICES_AS_OF.isoformat()

    # Default token threshold for tiered pricing (200k tokens)
    TIERED_THRESHOLD = 200_000
    # OpenAI's long-context tier starts above 272K input tokens (the _above_272k keys)
    OPENAI_LONG_CONTEXT_THRESHOLD = 272_000

    # Model pricing data (costs per token)
    # Based on LiteLLM pricing data
    MODEL_PRICING = {
        # #2782: the same two pages, read on 2026-12-24.
        "claude-opus-5-6": {
            "input": 4.00 / 1_000_000,
            "output": 20.00 / 1_000_000,
            "cache_creation": 5.00 / 1_000_000,
            "cache_read": 0.20 / 1_000_000,
        },
        "claude-sonnet-5-6": {
            "input": 2.00 / 1_000_000,
            "output": 10.00 / 1_000_000,
            "cache_creation": 2.50 / 1_000_000,
            "cache_read": 0.10 / 1_000_000,
        },
        "claude-fable-5-2": {
            "input": 8.00 / 1_000_000,
            "output": 40.00 / 1_000_000,
            "cache_creation": 10.00 / 1_000_000,
            "cache_read": 0.20 / 1_000_000,
        },
        "claude-fable-5-1": {
            "input": 10.00 / 1_000_000,
            "output": 50.00 / 1_000_000,
            "cache_creation": 12.50 / 1_000_000,
            "cache_read": 0.25 / 1_000_000,
        },
        # Haiku 5.5: a request whose prompt, cache reads and writes included, is over 100,000 tokens pays the
        # "long_prompt" rates for every class (see prompt_rates).
        "claude-haiku-5-5": {
            "input": 0.10 / 1_000_000, "output": 0.50 / 1_000_000,
            "cache_creation": 0.125 / 1_000_000, "cache_read": 0.01 / 1_000_000,
            "long_prompt": {
                "above": 100_000,
                "input": 0.50 / 1_000_000, "output": 2.50 / 1_000_000,
                "cache_creation": 0.625 / 1_000_000, "cache_read": 0.05 / 1_000_000,
            },
        },
        "gpt-6.3-astra": {
            "input": 8.00 / 1_000_000, "cache_read": 0.40 / 1_000_000, "output": 40.00 / 1_000_000,
            "input_above_272k": 16.00 / 1_000_000, "cache_read_above_272k": 0.80 / 1_000_000,
            "output_above_272k": 60.00 / 1_000_000,
        },
        # v4.4.1 (#1565 follow-up): checked against the published API price lists on 2026-11-29, USD per token.
        # Claude: platform.claude.com/docs/en/about-claude/pricing. cache_creation is the 5-minute cache write. These
        # models price the full context window at one rate (no tier).
        "claude-opus-5-5": {
            "input": 4.00 / 1_000_000,
            "output": 20.00 / 1_000_000,
            "cache_creation": 5.00 / 1_000_000,
            "cache_read": 0.20 / 1_000_000,
        },
        "claude-sonnet-5-5": {
            "input": 2.00 / 1_000_000,
            "output": 10.00 / 1_000_000,
            "cache_creation": 2.50 / 1_000_000,
            "cache_read": 0.10 / 1_000_000,
        },
        "claude-opus-5": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        # Claude Sonnet 5: its introductory $2 / $10 became the standard price (the September increase was cancelled).
        "claude-sonnet-5": {
            "input": 2.00 / 1_000_000,
            "output": 10.00 / 1_000_000,
            "cache_creation": 2.50 / 1_000_000,
            "cache_read": 0.20 / 1_000_000,
        },
        # OpenAI (Codex members): developers.openai.com/api/docs/pricing, standard tier. "Short context: <=272K input
        # tokens. Long context: >272K input tokens." The long-context prices are the _above_272k keys.
        "gpt-6.2-sol": {
            "input": 2.00 / 1_000_000, "cache_read": 0.10 / 1_000_000, "output": 10.00 / 1_000_000,
            "input_above_272k": 4.00 / 1_000_000, "cache_read_above_272k": 0.20 / 1_000_000,
            "output_above_272k": 15.00 / 1_000_000,
        },
        "gpt-6.2-astra": {
            "input": 8.00 / 1_000_000, "cache_read": 0.40 / 1_000_000, "output": 40.00 / 1_000_000,
            "input_above_272k": 16.00 / 1_000_000, "cache_read_above_272k": 0.80 / 1_000_000,
            "output_above_272k": 60.00 / 1_000_000,
        },
        "gpt-6.1-terra": {
            "input": 1.00 / 1_000_000, "cache_read": 0.05 / 1_000_000, "output": 5.00 / 1_000_000,
            "input_above_272k": 2.00 / 1_000_000, "cache_read_above_272k": 0.10 / 1_000_000,
            "output_above_272k": 7.50 / 1_000_000,
        },
        "gpt-6.1-sol": {
            "input": 2.00 / 1_000_000, "cache_read": 0.10 / 1_000_000, "output": 10.00 / 1_000_000,
            "input_above_272k": 4.00 / 1_000_000, "cache_read_above_272k": 0.20 / 1_000_000,
            "output_above_272k": 15.00 / 1_000_000,
        },
        # Claude Fable 5 (June 2026)
        "claude-fable-5": {
            "input": 10.00 / 1_000_000,
            "output": 50.00 / 1_000_000,
            "cache_creation": 12.50 / 1_000_000,
            "cache_read": 1.00 / 1_000_000,
        },
        # Claude Mythos 5 (June 2026, limited availability)
        "claude-mythos-5": {
            "input": 10.00 / 1_000_000,
            "output": 50.00 / 1_000_000,
            "cache_creation": 12.50 / 1_000_000,
            "cache_read": 1.00 / 1_000_000,
        },
        # Claude Opus 4.x current aliases (2025-2026)
        "claude-opus-4-8": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        "claude-opus-4-7": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        "claude-opus-4-6": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        "claude-opus-4-5": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        # Claude Sonnet 4.x current aliases (2025-2026)
        "claude-sonnet-4-6": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
        },
        "claude-sonnet-4-5": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
        },
        # Claude Haiku 4.5 (October 2025)
        "claude-haiku-4-5": {
            "input": 1.00 / 1_000_000,
            "output": 5.00 / 1_000_000,
            "cache_creation": 1.25 / 1_000_000,
            "cache_read": 0.10 / 1_000_000,
        },
        # Claude Sonnet 4 (May 2025)
        "claude-sonnet-4-20250514": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
            "input_above_200k": 6.00 / 1_000_000,
            "output_above_200k": 22.50 / 1_000_000,
            "cache_creation_above_200k": 7.50 / 1_000_000,
            "cache_read_above_200k": 0.60 / 1_000_000,
        },
        # Claude Opus 4 (May 2025)
        "claude-opus-4-20250514": {
            "input": 15.00 / 1_000_000,
            "output": 75.00 / 1_000_000,
            "cache_creation": 18.75 / 1_000_000,
            "cache_read": 1.50 / 1_000_000,
            "input_above_200k": 30.00 / 1_000_000,
            "output_above_200k": 112.50 / 1_000_000,
            "cache_creation_above_200k": 37.50 / 1_000_000,
            "cache_read_above_200k": 3.00 / 1_000_000,
        },
        # Claude Opus 4.5 (November 2025)
        "claude-opus-4-5-20251101": {
            "input": 5.00 / 1_000_000,
            "output": 25.00 / 1_000_000,
            "cache_creation": 6.25 / 1_000_000,
            "cache_read": 0.50 / 1_000_000,
        },
        # Claude 3.5 Sonnet (October 2024)
        "claude-3-5-sonnet-20241022": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
        },
        # Claude 3.5 Sonnet (June 2024)
        "claude-3-5-sonnet-20240620": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
        },
        # Claude 3.5 Haiku (October 2024)
        "claude-3-5-haiku-20241022": {
            "input": 0.80 / 1_000_000,
            "output": 4.00 / 1_000_000,
            "cache_creation": 1.00 / 1_000_000,
            "cache_read": 0.08 / 1_000_000,
        },
        # Claude 3 Opus (February 2024)
        "claude-3-opus-20240229": {
            "input": 15.00 / 1_000_000,
            "output": 75.00 / 1_000_000,
            "cache_creation": 18.75 / 1_000_000,
            "cache_read": 1.50 / 1_000_000,
        },
        # Claude 3 Sonnet (February 2024)
        "claude-3-sonnet-20240229": {
            "input": 3.00 / 1_000_000,
            "output": 15.00 / 1_000_000,
            "cache_creation": 3.75 / 1_000_000,
            "cache_read": 0.30 / 1_000_000,
        },
        # Claude 3 Haiku (March 2024)
        "claude-3-haiku-20240307": {
            "input": 0.25 / 1_000_000,
            "output": 1.25 / 1_000_000,
            "cache_creation": 0.30 / 1_000_000,
            "cache_read": 0.03 / 1_000_000,
        },
    }

    # The forms one model id takes: a path or "[region.]provider." prefix, and a "[1m]" or Bedrock "-v1:0" suffix.
    _ID_PREFIX = re.compile(r"^(?:.*/)?(?:(?:[a-z-]+\.)?(?:anthropic|openai)\.)?")
    _ID_SUFFIX = re.compile(r"(?:-v\d+(?::\d+)?)?(?:\[1m\])?$")
    _ID_DATE = re.compile(r"[-@]\d{8}$")

    def get_model_pricing(self, model_name: str) -> Optional[dict]:
        """Get pricing data for a model.

        #2782: only the forms of one id are ignored (prefix, date, suffix, a left-out "claude-"). Nothing else is:
        a newer version never takes an older version's price.

        Args:
            model_name: Model name (e.g., "claude-sonnet-4-20250514")

        Returns:
            Pricing dict or None if model not found
        """
        name = self._ID_SUFFIX.sub("", self._ID_PREFIX.sub("", model_name.lower(), count=1), count=1)
        names = (name, f"claude-{name}")
        for candidate in names:
            if candidate in self.MODEL_PRICING:
                return self.MODEL_PRICING[candidate]

        undated = {self._ID_DATE.sub("", candidate) for candidate in names}
        for key, price in self.MODEL_PRICING.items():
            if self._ID_DATE.sub("", key) in undated:
                return price
        return None

    @classmethod
    def prompt_rates(cls, price: dict, prompt_tokens: int) -> dict:
        """The rates of one request: a long prompt moves the whole request to the model's long-prompt rates."""
        long = price.get("long_prompt")
        if long and prompt_tokens > long["above"]:
            return long
        if prompt_tokens > cls.OPENAI_LONG_CONTEXT_THRESHOLD and "input_above_272k" in price:
            return {name.removesuffix("_above_272k"): rate for name, rate in price.items()
                    if name.endswith("_above_272k")}
        return price

    def dated_price(self, model_name: str) -> Optional[dict]:
        """#1249: the dated price of exactly this model, or None. Only a provider prefix is ignored.

        Unlike get_model_pricing, no family prefix is stripped and no substring is matched: a newer model is never
        priced as an older one, and an unpriced model reads unknown, never zero.
        """
        if model_name in self.MODEL_PRICING:
            return self.MODEL_PRICING[model_name]
        for prefix in ("anthropic/", "anthropic.", "openai/", "openai."):  # a provider-prefixed model id
            if model_name.startswith(prefix) and model_name[len(prefix):] in self.MODEL_PRICING:
                return self.MODEL_PRICING[model_name[len(prefix):]]
        return None

    def calculate_tiered_cost(
        self,
        total_tokens: int,
        base_price: Optional[float],
        tiered_price: Optional[float],
        threshold: int = TIERED_THRESHOLD,
    ) -> float:
        """Calculate cost with tiered pricing.

        For models with 1M context window, tokens above threshold are charged
        at a higher rate.

        Args:
            total_tokens: Total number of tokens
            base_price: Price per token for tokens up to threshold
            tiered_price: Price per token for tokens above threshold
            threshold: Token threshold for tiered pricing

        Returns:
            Total cost in USD
        """
        if total_tokens <= 0:
            return 0.0

        if total_tokens > threshold and tiered_price is not None:
            tokens_below = min(total_tokens, threshold)
            tokens_above = max(0, total_tokens - threshold)

            tiered_cost = tokens_above * tiered_price
            if base_price is not None:
                tiered_cost += tokens_below * base_price
            return tiered_cost

        if base_price is not None:
            return total_tokens * base_price

        return 0.0

    def calculate_cost(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation_tokens: int = 0,
        cache_read_tokens: int = 0,
        model: Optional[str] = None,
    ) -> float:
        """Calculate the cost of one request's token usage.

        Args:
            input_tokens: Number of input tokens
            output_tokens: Number of output tokens
            cache_creation_tokens: Number of cache creation tokens
            cache_read_tokens: Number of cache read tokens
            model: Model name for pricing lookup

        Returns:
            Total cost in USD
        """
        if model is None:
            return 0.0

        pricing = self.get_model_pricing(model)
        if pricing is None:
            return 0.0
        pricing = self.prompt_rates(pricing, input_tokens + cache_creation_tokens + cache_read_tokens)

        # Calculate input cost (with tiered pricing if available)
        input_cost = self.calculate_tiered_cost(
            input_tokens,
            pricing.get("input"),
            pricing.get("input_above_200k"),
        )

        # Calculate output cost (with tiered pricing if available)
        output_cost = self.calculate_tiered_cost(
            output_tokens,
            pricing.get("output"),
            pricing.get("output_above_200k"),
        )

        # Calculate cache creation cost (with tiered pricing if available)
        cache_creation_cost = self.calculate_tiered_cost(
            cache_creation_tokens,
            pricing.get("cache_creation"),
            pricing.get("cache_creation_above_200k"),
        )

        # Calculate cache read cost (with tiered pricing if available)
        cache_read_cost = self.calculate_tiered_cost(
            cache_read_tokens,
            pricing.get("cache_read"),
            pricing.get("cache_read_above_200k"),
        )

        return input_cost + output_cost + cache_creation_cost + cache_read_cost

    def get_supported_models(self) -> list[str]:
        """Get list of supported model names."""
        return list(self.MODEL_PRICING.keys())
