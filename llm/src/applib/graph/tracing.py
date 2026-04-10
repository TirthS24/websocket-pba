"""
LangSmith tracing for the LangGraph flow.

Requires env: LANGSMITH_TRACING=true, LANGSMITH_API_KEY.
Optional: LANGSMITH_PROJECT, LANGSMITH_WORKSPACE_ID.

Future evals: When adding datasets, pass run_tree or config to LangSmith client
(e.g. dataset run_id in config) without changing this module's API.

Annotation queue (chat respond nodes + thread summarize):
  For streaming chat (SSE / WebSocket / SMS), runs are added from astream_events v2
  ``on_chain_end`` for LangGraph nodes ``web_respond``, ``sms_respond``,
  ``web_out_of_scope_respond``, ``sms_out_of_scope_respond``, and for thread summary
  the ``summarize`` node (see schedule_langgraph_respond_node_for_annotation_queue).
  That queues the graph node run so reviewers see state-shaped input/output, not inner
  LLM / RunnableSequence children.

  AsyncLLMAnnotationCallbackHandler (on_llm_end) remains available for other call sites
  that pass it via config; it is not attached to the main chat graph config in routes.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID
from typing import Any, AsyncIterator, Optional

from langchain_core.callbacks.base import BaseCallbackHandler, AsyncCallbackHandler
from langsmith import Client, traceable
from langsmith.async_client import AsyncClient
from langchain_core.outputs import LLMResult

logger = logging.getLogger(__name__)

# Seconds to wait between retries when run is not yet found (404) in LangSmith
_ANNOTATION_QUEUE_RETRY_INTERVAL = 3
# Max number of attempts (initial + retries) when adding run to annotation queue
_ANNOTATION_QUEUE_RETRY_LIMIT = 5


__all__ = [
    "traceable",
    "traced_astream_events",
    "traced_ainvoke",
    "schedule_langgraph_respond_node_for_annotation_queue",
]

"""
    For non-streaming endpoints, while generating summary, we need to trace the flow.
"""
@traceable(name="chat_graph_invoke", run_type="chain")
async def traced_ainvoke(graph: Any, input_state: dict) -> Any:
    """Run graph.ainvoke under a single LangSmith trace (e.g. for sync/SSE-style endpoints)."""
    return await graph.ainvoke(input_state)

"""
    For streaming endpoints, while performig chat conversation, we need to trace the flow.
"""
@traceable(
    name="chat_graph_stream",
    run_type="chain",
)
async def traced_astream_events(
    graph: Any,
    input_state: dict,
    config: dict,
    *,
    version: str = "v2",
) -> AsyncIterator[dict]:
    """
    Stream graph events under a single LangSmith trace so the entire run is visible.

    Use in consumers: async for event in traced_astream_events(graph, input_state, config): ...
    """
    async for event in graph.astream_events(
        input_state,
        config=config,
        version=version,
    ):
        yield event

def _run_id_for_annotation_queue(run_id: UUID, parent_run_id: Optional[UUID]) -> UUID:
    """Use parent (node) run for flatter LangSmith I/O; fall back to LLM run if no parent."""
    return parent_run_id if parent_run_id is not None else run_id


class LLMAnnotationCallbackHandler(BaseCallbackHandler):
    """Sync version - use for invoke/stream. Queues the parent node run (not the LLM run) for flatter I/O."""
    def __init__(self, queue_id: str):
        self.client = Client()
        self.queue_id = queue_id

    def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> None:
        try:
            queue_run_id = _run_id_for_annotation_queue(run_id, parent_run_id)
            self.client.add_runs_to_annotation_queue(self.queue_id, run_ids=[str(queue_run_id)])
        except Exception as e:
            # Never break the graph
            logger.warning("[LangSmith Callback] Failed to queue run %s: %s", queue_run_id, e)

def _is_404(e: BaseException) -> bool:
    """True if the exception indicates a 404 Not Found from the API."""
    if "404" in str(e):
        return True
    response = getattr(e, "response", None)
    if response is not None and getattr(response, "status_code", None) == 404:
        return True
    return False


async def _add_run_to_annotation_queue_with_retry(
    client: AsyncClient,
    queue_id: str,
    run_id: UUID,
    *,
    retry_interval: float = _ANNOTATION_QUEUE_RETRY_INTERVAL,
    retry_limit: int = _ANNOTATION_QUEUE_RETRY_LIMIT,
) -> None:
    """
    Add a run to the annotation queue, retrying on 404 until the run is persisted
    or retry_limit attempts are reached. Runs in the background so it does not
    block streaming or the API response.
    """
    run_id_str = str(run_id)
    for attempt in range(1, retry_limit + 1):
        try:
            await client.add_runs_to_annotation_queue(
                queue_id, run_ids=[run_id_str]
            )
            logger.debug(
                "[LangSmith] Run %s added to annotation queue %s", run_id_str, queue_id
            )
            return
        except Exception as e:
            if _is_404(e) and attempt < retry_limit:
                logger.debug(
                    "[LangSmith] Run %s not yet persisted, retry %s/%s in %ss: %s",
                    run_id_str,
                    attempt,
                    retry_limit,
                    retry_interval,
                    e,
                )
                await asyncio.sleep(retry_interval)
                continue
            if _is_404(e):
                logger.warning(
                    "[LangSmith Async Callback] Failed to queue run %s after %s attempts (run not found): %s",
                    run_id_str,
                    retry_limit,
                    e,
                )
            else:
                logger.warning(
                    "[LangSmith Async Callback] Failed to queue run %s: %s", run_id_str, e
                )
            return


class AsyncLLMAnnotationCallbackHandler(AsyncCallbackHandler):
    """Async version - use for astream/astream_events. Queues the parent node run (not the LLM run) for flatter I/O."""

    def __init__(self, queue_id: str):
        self.client = AsyncClient()
        self.queue_id = queue_id

    async def on_llm_end(
        self,
        response: LLMResult,
        *,
        run_id: UUID,
        parent_run_id: Optional[UUID] = None,
        **kwargs: Any,
    ) -> None:
        queue_run_id = _run_id_for_annotation_queue(run_id, parent_run_id)
        # Schedule add-to-queue in background so streaming/response is not blocked.
        # Retries on 404 until the run is persisted in LangSmith.
        asyncio.create_task(
            _add_run_to_annotation_queue_with_retry(
                self.client,
                self.queue_id,
                queue_run_id,
            )
        )


def schedule_langgraph_respond_node_for_annotation_queue(queue_id: str, event: dict[str, Any]) -> None:
    """Enqueue the LangGraph *respond* node run for human review (non-blocking).

    Uses astream_events v2 ``on_chain_end`` so the queued run is the graph node
    (``web_respond``, ``sms_respond``, ``web_out_of_scope_respond``, ``sms_out_of_scope_respond``,
    ``summarize``) with state-shaped input/output, not inner RunnableSequence / LLM children. Does not await the
    LangSmith API so streaming latency is unchanged.

    Call once per event inside the stream loop; no-ops unless the event is a respond node end.
    """
    if event.get("event") != "on_chain_end":
        return
    metadata = event.get("metadata") or {}
    langgraph_node = metadata.get("langgraph_node")
    name = event.get("name")
    _annotation_nodes = (
        "web_respond",
        "sms_respond",
        "web_out_of_scope_respond",
        "sms_out_of_scope_respond",
        "summarize",
        "",
    )
    if langgraph_node not in _annotation_nodes and name not in _annotation_nodes:
        return
    run_id_raw = event.get("run_id")
    if run_id_raw is None:
        return
    try:
        run_uuid = run_id_raw if isinstance(run_id_raw, UUID) else UUID(str(run_id_raw))
    except (ValueError, TypeError):
        logger.warning(
            "[LangSmith] Skipping annotation queue: invalid run_id on respond node: %s",
            run_id_raw,
        )
        return
    client = AsyncClient()
    asyncio.create_task(
        _add_run_to_annotation_queue_with_retry(client, queue_id, run_uuid)
    )