"""LangGraph workflow definition for analyzing one company across multiple services.

Workflow topology:
    START -> resolve -> collect -> index --Send(per service)--> [prefilter -> extract -> verify -> score]
          -> finalize -> END

When a service's prefilter fingerprint matches the stored fingerprint in incremental mode,
the service subgraph jumps directly from `prefilter` to `score` without invoking the LLM.
"""

from collections.abc import Callable
from typing import Any

from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy, Send

from leadradar_ai.contracts import AnalysisInput
from leadradar_ai.errors import AnalysisPaused, LeadRadarAIError
from leadradar_ai.pipeline.deps import AnalysisDeps
from leadradar_ai.pipeline.nodes import Nodes
from leadradar_ai.pipeline.state import AnalysisOutput, AnalysisState, ServiceOutput, ServiceState


def _is_transient_error(exc: Exception) -> bool:
    """Retry transient I/O errors on indexing, never domain errors such as QuotaExhausted."""
    return not isinstance(exc, LeadRadarAIError) and isinstance(exc, (ConnectionError, TimeoutError, OSError))


def _route_or_end(next_node: str) -> Callable[[ServiceState], str]:
    def route(state: ServiceState) -> str:
        return END if state.get("failed") else next_node

    return route


def _route_after_prefilter(state: ServiceState) -> str:
    if state.get("failed"):
        return END
    return "score" if state.get("skip_extraction") else "extract"


def _fan_out_services(state: AnalysisState) -> list[Send]:
    inp = state["input"]
    return [
        Send("service", {"input": inp, "company": state["company"], "service": service})
        for service in inp.services
    ]


def build_service_graph(nodes: Nodes) -> Any:
    """Build the per-service subgraph: prefilter -> (extract -> verify)? -> score."""
    graph = StateGraph(ServiceState, output_schema=ServiceOutput)
    graph.add_node("prefilter", nodes.prefilter)
    graph.add_node("extract", nodes.extract)
    graph.add_node("verify", nodes.verify)
    graph.add_node("score", nodes.score)

    graph.add_edge(START, "prefilter")
    graph.add_conditional_edges("prefilter", _route_after_prefilter, ["extract", "score", END])
    graph.add_conditional_edges("extract", _route_or_end("verify"), ["verify", END])
    graph.add_conditional_edges("verify", _route_or_end("score"), ["score", END])
    graph.add_edge("score", END)
    return graph.compile()


def build_analysis_graph(deps: AnalysisDeps) -> Any:
    """Build the full company analysis graph with parallel service subgraphs and optional checkpointing."""
    nodes = Nodes(deps)
    graph = StateGraph(AnalysisState, output_schema=AnalysisOutput)
    graph.add_node("resolve", nodes.resolve)
    graph.add_node("collect", nodes.collect)
    graph.add_node(
        "index",
        nodes.index,
        retry_policy=RetryPolicy(max_attempts=3, retry_on=_is_transient_error),
    )
    graph.add_node("service", build_service_graph(nodes))
    graph.add_node("finalize", nodes.finalize)

    graph.add_edge(START, "resolve")
    graph.add_edge("resolve", "collect")
    graph.add_edge("collect", "index")
    graph.add_conditional_edges("index", _fan_out_services, ["service"])
    graph.add_edge("service", "finalize")
    graph.add_edge("finalize", END)
    return graph.compile(checkpointer=deps.checkpointer)


def thread_config(inp: AnalysisInput) -> dict[str, Any]:
    """Build the LangGraph thread configuration used to checkpoint one (run, company) pair."""
    return {"configurable": {"thread_id": f"{inp.run_id}:{inp.company.id}"}}


async def run_analysis(graph: Any, inp: AnalysisInput) -> AnalysisOutput:
    """Execute or resume a company analysis graph, raising `AnalysisPaused` if LLM quota ran out."""
    config = thread_config(inp)
    output: AnalysisOutput | None = None

    if graph.checkpointer is not None:
        snapshot = await graph.aget_state(config)
        if snapshot.next:
            output = await graph.ainvoke(None, config)

    if output is None:
        output = await graph.ainvoke({"input": inp}, config)

    paused_services = [
        str(outcome.service_id) for outcome in output.get("outcomes", []) if outcome.status == "paused"
    ]
    if paused_services:
        raise AnalysisPaused("main", paused_services, output)
    return output
