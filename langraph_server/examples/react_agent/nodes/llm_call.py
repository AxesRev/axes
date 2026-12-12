import logging
from typing import Any, cast

from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.runtime import Runtime

from examples.react_agent.context import Context
from examples.react_agent.grant_ways import format_grant_requirements, held_subject_ids
from examples.react_agent.graph_schema_prompt import build_graph_schema_block
from examples.react_agent.nodes.tools import OPENAI_STRICT_METADATA, _get_all_tools
from examples.react_agent.state import State
from examples.react_agent.tenant_agent_context_prompt import build_tenant_agent_context_block
from examples.react_agent.user_context_prompt import build_user_context_block
from examples.react_agent.utils import load_chat_model

logger = logging.getLogger(__name__)


async def call_model(
    state: State,
    runtime: Runtime[Context],
    *,
    tools: list[Any] | None = None,
) -> dict[str, list[AIMessage]]:
    """Call the LLM powering our "agent"."""
    logger.info("Node call_model: starting (messages in state: %d)", len(state.messages))
    if tools is None:
        tools = await _get_all_tools(runtime)
    logger.info("Node call_model: %d tool(s) available: %s", len(tools), [t.name for t in tools])
    if runtime.context.model.startswith("openai/"):
        # Already-converted tools keep their "strict" flag through bind_tools; the rest are sent as they are.
        tools = [
            convert_to_openai_tool(tool, strict=strict)
            if (strict := (getattr(tool, "metadata", None) or {}).get(OPENAI_STRICT_METADATA)) is not None
            else tool
            for tool in tools
        ]
    model = load_chat_model(
        runtime.context.model,
        thinking_budget_tokens=runtime.context.thinking_budget_tokens,
        reasoning_effort=runtime.context.reasoning_effort,
    ).bind_tools(tools)

    system_message = runtime.context.system_prompt.format(
        user_context=build_user_context_block(state.user_contexts),
        user_context_details=build_user_context_block(state.user_contexts, details=True),
        doc_corpus_context=state.doc_corpus_context.strip(),
        graph_schema=build_graph_schema_block(state.graph_schema),
        tenant_agent_context=build_tenant_agent_context_block(state.tenant_agent_context),
        grant_ways=format_grant_requirements(state.grant_requirements, held_subject_ids(state.user_contexts)),
    )

    response = cast(
        "AIMessage",
        await model.ainvoke([{"role": "system", "content": system_message}, *state.messages]),
    )

    if state.is_last_step and response.tool_calls:
        logger.warning("Node call_model: reached last step with pending tool calls — aborting")
        return {
            "messages": [
                AIMessage(
                    id=response.id,
                    content="Sorry, I could not find an answer to your question in the specified number of steps.",
                )
            ]
        }

    if response.tool_calls:
        logger.info(
            "Node call_model: done — LLM requested %d tool call(s): %s",
            len(response.tool_calls),
            [tc["name"] for tc in response.tool_calls],
        )
    else:
        logger.info("Node call_model: done — LLM produced final response")
    return {"messages": [response]}
