"""Claude calls through Pydantic AI, with cost logging and a daily spend cap."""

import sqlite3
from typing import Literal, TypeVar

from pydantic import BaseModel
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.usage import RunUsage, UsageLimits

from core import config
from core.db import spent_today
from core.keychain import get_secret

# USD per million tokens: input, output, cache read, cache write.
PRICES = {"claude-opus-5-6": (4.00, 20.00, 0.20, 5.00)}

MAX_OUTPUT_TOKENS = 8000
MAX_REQUESTS = 2  # the first try plus one retry if the answer doesn't fit the schema

T = TypeVar("T", bound=BaseModel)


class SpendCapReached(RuntimeError):
    """Stop the run: today's budget is used."""


class ClaudeUnavailable(RuntimeError):
    """Stop the run: bad key, no credit or an outage. The next lead would fail too."""


class BadAnswer(RuntimeError):
    """Only this lead failed; the run can carry on."""


def cost_usd(model: str, usage: RunUsage) -> float:
    price_in, price_out, price_read, price_write = PRICES[model]
    # Pydantic AI's input_tokens already includes cached tokens.
    fresh = usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens
    return (
        fresh * price_in
        + usage.output_tokens * price_out
        + usage.cache_read_tokens * price_read
        + usage.cache_write_tokens * price_write
    ) / 1_000_000


class LLM:
    def __init__(self, db: sqlite3.Connection, model: Model | None = None):
        self.db = db
        self.model = model or AnthropicModel(
            config.MODEL, provider=AnthropicProvider(api_key=get_secret("anthropic_api_key"))
        )

    def ask(
        self,
        purpose: str,
        output_type: type[T],
        instructions: str,
        prompt: str,
        effort: Literal["low", "medium", "high"] = "medium",
    ) -> T:
        self._check_budget(len(instructions) + len(prompt))
        agent = Agent(
            self.model,
            output_type=NativeOutput(output_type),
            instructions=instructions,
            model_settings=AnthropicModelSettings(
                max_tokens=MAX_OUTPUT_TOKENS, anthropic_effort=effort
            ),
            retries=MAX_REQUESTS - 1,
        )
        usage = RunUsage()  # passed in so failed calls are still costed
        try:
            return agent.run_sync(
                prompt, usage=usage, usage_limits=UsageLimits(request_limit=MAX_REQUESTS)
            ).output
        except ModelAPIError as error:
            raise ClaudeUnavailable(f"Claude call failed: {error}") from error
        except (UnexpectedModelBehavior, UsageLimitExceeded) as error:
            raise BadAnswer(f"Claude gave no usable answer: {error}") from error
        finally:
            self.db.execute(
                "INSERT INTO costs (purpose, model, input_tokens, output_tokens, usd)"
                " VALUES (?, ?, ?, ?, ?)",
                (purpose, config.MODEL, usage.input_tokens, usage.output_tokens,
                 cost_usd(config.MODEL, usage)),
            )

    def _check_budget(self, prompt_chars: int) -> None:
        # Reserve the worst case for the whole call, so the cap holds even after a retry.
        price_in, price_out, *_ = PRICES[config.MODEL]
        input_tokens = prompt_chars / 2 + MAX_OUTPUT_TOKENS  # a retry resends the first answer
        worst = MAX_REQUESTS * (input_tokens * price_in + MAX_OUTPUT_TOKENS * price_out) / 1_000_000
        spent = spent_today(self.db)
        if spent + worst > config.DAILY_SPEND_CAP_USD:
            raise SpendCapReached(
                f"Daily cap of ${config.DAILY_SPEND_CAP_USD:.2f} reached (${spent:.2f} spent)"
            )
