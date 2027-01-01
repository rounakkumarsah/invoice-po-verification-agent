import os
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal

os.environ.setdefault("LANGGRAPH_STRICT_MSGPACK", "true")

from fastapi import FastAPI, HTTPException, Request, status
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from src.config import settings
from src.graph.workflow import build_invoice_graph
from src.services.llm import get_embedder, get_extractor


class VerifyInvoiceRequest(BaseModel):
    raw_invoice_text: str = Field(..., min_length=10)
    thread_id: str | None = None


class ConfirmedAliasInput(BaseModel):
    raw_description: str = Field(..., min_length=1)
    sku_id: int
    uom_conversion_factor: str = "1.0"


class HumanDecisionRequest(BaseModel):
    interrupt_id: str = Field(..., min_length=1)
    decision: Literal["APPROVED", "REJECTED"]
    actor: str = Field(..., min_length=2)
    note: str | None = None
    confirmed_aliases: list[ConfirmedAliasInput] = Field(default_factory=list)


class InvoiceStatusResponse(BaseModel):
    thread_id: str
    status: Literal["APPROVED", "REJECTED", "PENDING_REVIEW"]
    interrupt_id: str | None = None
    invoice_db_id: int | None = None
    audit_result: dict[str, Any] | None = None
    policy_clauses: list[dict[str, Any]] = Field(default_factory=list)


@asynccontextmanager
async def thread_lock(lock_pool: AsyncConnectionPool, thread_id: str):
    async with lock_pool.connection() as conn:
        cur = await conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s, 0)) AS ok",
            (thread_id,),
        )
        if not (await cur.fetchone())["ok"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Thread {thread_id} is currently locked by another request.",
            )
        try:
            yield
        finally:
            await conn.execute(
                "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                (thread_id,),
            )


def create_app(extractor=None, embedder=None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        kw = {"autocommit": True, "row_factory": dict_row, "prepare_threshold": None}
        async with (
            AsyncConnectionPool(
                conninfo=settings.database_url,
                min_size=2,
                max_size=15,
                open=False,
                check=AsyncConnectionPool.check_connection,
                kwargs=kw,
            ) as pool,
            AsyncConnectionPool(
                conninfo=settings.direct_database_url,
                min_size=1,
                max_size=5,
                open=False,
                check=AsyncConnectionPool.check_connection,
                kwargs=kw,
            ) as lock_pool,
        ):
            await pool.open()
            await lock_pool.open()
            checkpointer = AsyncPostgresSaver(pool)
            builder = build_invoice_graph(
                pool=pool,
                extractor=extractor or get_extractor(),
                embedder=embedder or get_embedder(),
            )
            app.state.pool = pool
            app.state.lock_pool = lock_pool
            app.state.graph = builder.compile(checkpointer=checkpointer)
            yield

    app = FastAPI(title="Invoice-to-PO Verification Agent", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health(request: Request):
        async with request.app.state.pool.connection() as conn:
            await conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.post("/invoices/verify", response_model=InvoiceStatusResponse)
    async def verify_invoice(body: VerifyInvoiceRequest, request: Request):
        thread_id = body.thread_id or f"inv-{uuid.uuid4().hex[:12]}"
        cfg = {"configurable": {"thread_id": thread_id}}
        graph = request.app.state.graph

        async with thread_lock(request.app.state.lock_pool, thread_id):
            await graph.ainvoke(
                {"thread_id": thread_id, "raw_invoice_text": body.raw_invoice_text},
                config=cfg,
                durability="sync",
            )
            snap = await graph.aget_state(cfg)

        return _snapshot_to_response(thread_id, snap)

    @app.get("/invoices/{thread_id}", response_model=InvoiceStatusResponse)
    async def get_invoice_status(thread_id: str, request: Request):
        cfg = {"configurable": {"thread_id": thread_id}}
        snap = await request.app.state.graph.aget_state(cfg)
        if not snap.values:
            raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
        return _snapshot_to_response(thread_id, snap)

    @app.post("/invoices/{thread_id}/decision", response_model=InvoiceStatusResponse)
    async def submit_human_decision(
        thread_id: str, body: HumanDecisionRequest, request: Request
    ):
        cfg = {"configurable": {"thread_id": thread_id}}
        graph = request.app.state.graph

        async with thread_lock(request.app.state.lock_pool, thread_id):
            snap = await graph.aget_state(cfg)
            if not snap.values:
                raise HTTPException(status_code=404, detail=f"Thread {thread_id} not found")
            active_ids = {intr.id for intr in snap.interrupts}
            if body.interrupt_id not in active_ids:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Interrupt is stale, invalid, or already resolved.",
                )

            await graph.ainvoke(
                Command(resume=body.model_dump(mode="json")),
                config=cfg,
                durability="sync",
            )
            updated_snap = await graph.aget_state(cfg)

        return _snapshot_to_response(thread_id, updated_snap)

    return app


def _snapshot_to_response(thread_id: str, snap) -> InvoiceStatusResponse:
    vals = snap.values
    if snap.interrupts:
        return InvoiceStatusResponse(
            thread_id=thread_id,
            status="PENDING_REVIEW",
            interrupt_id=snap.interrupts[0].id,
            invoice_db_id=vals.get("invoice_db_id"),
            audit_result=vals.get("audit_result"),
            policy_clauses=vals.get("policy_clauses", []),
        )
    return InvoiceStatusResponse(
        thread_id=thread_id,
        status=vals["final_status"],
        interrupt_id=None,
        invoice_db_id=vals.get("invoice_db_id"),
        audit_result=vals.get("audit_result"),
        policy_clauses=vals.get("policy_clauses", []),
    )


app = create_app()