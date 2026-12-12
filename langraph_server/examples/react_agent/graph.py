from typing import Literal

from langgraph.graph import StateGraph

from examples.react_agent.context import Context
from examples.react_agent.grant_ways import has_requested_access, held_subject_ids
from examples.react_agent.nodes.detect_relevant_apps import detect_relevant_apps
from examples.react_agent.nodes.doc_corpus_context import load_doc_corpus_context
from examples.react_agent.nodes.existing_access_response import respond_existing_access
from examples.react_agent.nodes.graph_schema import load_graph_schema
from examples.react_agent.nodes.unsupported_app_response import respond_unsupported_app
from examples.react_agent.nodes.user_context import load_user_context
from examples.react_agent.state import InputState, State
from examples.react_agent.subgraphs.access_grant_execution import run_access_grant_execution
from examples.react_agent.subgraphs.access_request_evaluation import run_access_request_evaluation
from examples.react_agent.subgraphs.permission_detection import (
    make_permission_detection_graph,
    make_permission_detection_node,
)


def route_after_detect_relevant_apps(state: State) -> Literal["load_user_context", "respond_unsupported_app"]:
    if state.selected_apps:
        return "load_user_context"
    return "respond_unsupported_app"


def route_after_permission_detection(
    state: State,
) -> Literal["respond_existing_access", "access_request_evaluation", "__end__"]:
    if not state.grant_requirements:
        return "__end__"
    if has_requested_access(state.grant_requirements, held_subject_ids(state.user_contexts)):
        return "respond_existing_access"
    return "access_request_evaluation"


def route_after_access_request_evaluation(state: State) -> Literal["access_grant_execution", "__end__"]:
    if state.access_evaluation is not None and state.access_evaluation.should_grant:
        return "access_grant_execution"
    return "__end__"


async def graph():
    permission_detection_graph = make_permission_detection_graph()

    builder = StateGraph(State, input_schema=InputState, context_schema=Context)
    builder.add_node("detect_relevant_apps", detect_relevant_apps)
    builder.add_node(load_user_context)
    builder.add_node(load_doc_corpus_context)
    builder.add_node(load_graph_schema)
    builder.add_node("respond_unsupported_app", respond_unsupported_app)
    builder.add_node("permission_detection", make_permission_detection_node(permission_detection_graph))
    builder.add_node("respond_existing_access", respond_existing_access)
    builder.add_node("access_request_evaluation", run_access_request_evaluation)
    builder.add_node("access_grant_execution", run_access_grant_execution)

    builder.add_edge("__start__", "detect_relevant_apps")
    builder.add_conditional_edges(
        "detect_relevant_apps",
        route_after_detect_relevant_apps,
        ["load_user_context", "respond_unsupported_app"],
    )
    builder.add_edge("load_user_context", "load_doc_corpus_context")
    builder.add_edge("load_doc_corpus_context", "load_graph_schema")
    builder.add_edge("load_graph_schema", "permission_detection")
    builder.add_edge("respond_unsupported_app", "__end__")
    builder.add_conditional_edges(
        "permission_detection",
        route_after_permission_detection,
        ["respond_existing_access", "access_request_evaluation", "__end__"],
    )
    builder.add_edge("respond_existing_access", "__end__")
    builder.add_conditional_edges(
        "access_request_evaluation",
        route_after_access_request_evaluation,
        ["access_grant_execution", "__end__"],
    )
    builder.add_edge("access_grant_execution", "__end__")
    return builder.compile(name="ReAct Agent")
