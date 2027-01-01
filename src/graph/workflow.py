import os

os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")

from langgraph.graph import END, START, StateGraph
from psycopg_pool import AsyncConnectionPool

from src.graph.nodes import make_nodes
from src.graph.state import InvoiceGraphState
from src.models.schemas import AuditDecision
from src.services.llm import InvoiceExtractor, TextEmbedder


def _route_after_audit(state: InvoiceGraphState) -> str:
    decision = state["audit_result"]["decision"]
    if decision == AuditDecision.HUMAN_REVIEW:
        return "human_review"
    return "commit_ledger"


def build_invoice_graph(
    pool: AsyncConnectionPool,
    extractor: InvoiceExtractor,
    embedder: TextEmbedder,
) -> StateGraph:
    nodes = make_nodes(pool, extractor, embedder)

    builder = StateGraph(InvoiceGraphState)
    builder.add_node("extract_invoice", nodes["extract_invoice"])
    builder.add_node("retrieve_and_audit", nodes["retrieve_and_audit"])
    builder.add_node("human_review", nodes["human_review"])
    builder.add_node("commit_ledger", nodes["commit_ledger"])

    builder.add_edge(START, "extract_invoice")
    builder.add_edge("extract_invoice", "retrieve_and_audit")
    builder.add_conditional_edges(
        "retrieve_and_audit",
        _route_after_audit,
        {"human_review": "human_review", "commit_ledger": "commit_ledger"},
    )
    builder.add_edge("human_review", "commit_ledger")
    builder.add_edge("commit_ledger", END)
    return builder