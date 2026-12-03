import asyncio

import pytest

from utils.token_usage import record_token_usage, token_usage_scope


def test_token_usage_separates_provider_usage_from_estimates():
    async def run():
        async with token_usage_scope("request") as request:
            async with token_usage_scope("field", field_id="A") as field:
                record_token_usage("chat", {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14})
            async with token_usage_scope("field", field_id="B") as estimated_field:
                record_token_usage("chat", None, estimated_prompt_tokens=6, estimated_completion_tokens=2)
        return request.snapshot(), field.snapshot(), estimated_field.snapshot()

    request, actual, estimated = asyncio.run(run())
    assert request["actual"]["total_tokens"] == 14
    assert request["estimated"]["total_tokens"] == 8
    assert request["actual_calls"] == 1
    assert request["estimated_calls"] == 1
    assert actual["actual"]["total_tokens"] == 14
    assert estimated["estimated"]["total_tokens"] == 8


@pytest.mark.asyncio
async def test_parallel_scopes_keep_child_usage_isolated_and_parent_aggregated():
    async with token_usage_scope("request") as request:
        async def worker(field_id, tokens):
            async with token_usage_scope("field", field_id=field_id) as field:
                await asyncio.sleep(0)
                record_token_usage("chat", {"total_tokens": tokens})
            return field.snapshot()

        left, right = await asyncio.gather(worker("left", 3), worker("right", 7))

    assert left["actual"]["total_tokens"] == 3
    assert right["actual"]["total_tokens"] == 7
    assert request.snapshot()["actual"]["total_tokens"] == 10
