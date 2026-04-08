from applib.config import config
from applib.graph.graph_manager import get_graph
from applib.graph.nodes import run_thread_summarize
from applib.llms import get_bedrock_converse_model
from applib.models.api import ChatRequest, EndEvent, ErrorEvent, EscalationEvent, HumanConversation, SummarizeRequest, ThreadHistoryRequest, TokenEvent, SessionConnectRequest, SmsChatRequest, Channel
from applib.prompts.templates import JinjaEnvironments
from applib.helpers import get_utc_now, message_content_str, message_content_str_stream_chunk
from applib.prompts import prompts
from applib.state import State
from applib.textcontent import static_messages
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage, AIMessage
from types import SimpleNamespace
from typing import AsyncGenerator, Any
from applib.graph.tracing import (
    schedule_langgraph_respond_node_for_annotation_queue,
    traceable,
    traced_astream_events,
)
import hashlib
import json
import uuid

# LangGraph node names whose LLM stream chunks are user-facing tokens. Intent routers and
# other internal LLM steps also emit on_chat_model_stream; they must be excluded from WS/SSE.
_STREAM_TOKEN_LANGGRAPH_NODES = frozenset({
    "sms_respond",
    "web_respond",
    "sms_out_of_scope_respond",
    "web_out_of_scope_respond",
})

router = APIRouter()


def create_state_from_chat_request(request: ChatRequest) -> State:
    """Build initial graph state from a ChatRequest.

    Message is stored as-is (no invoice in user message) so history/summary stay clean.
    When invoice is present it is stored in state and injected into the system prompt
    at respond time only; it is never returned in chat history or included in summaries.
    """
    state = {
        "thread_id": request.thread_id,
        "messages": [
            HumanMessage(
                content=request.message,
                id=str(uuid.uuid4()),
                additional_kwargs={"timestamp": get_utc_now()},
            )
        ],
        "channel": request.channel,
    }
    
    optional_attributes = (
        "invoice",
        "stripe_payment_link",
        "webapp_link",
    )

    for attribute in optional_attributes:
        if (value := getattr(request, attribute, None)) is not None:
            state[attribute] = value

    return state


def create_state_from_sms_request(request: SmsChatRequest) -> State:
    """Build initial graph state for POST /chat/sms (channel=SMS, invoice optional)."""
    state = {
        "thread_id": request.thread_id,
        "messages": [
            HumanMessage(
                content=request.message,
                id=str(uuid.uuid4()),
                additional_kwargs={"timestamp": get_utc_now()},
            )
        ],
        "channel": Channel.SMS,
        "webapp_link": request.webapp_link,
    }
    return state


def get_message_post_script_for_sms(webapp_link: str = "") -> str:
    """Return the SMS message_post_script static text (from static_messages)."""
    text = static_messages.message_post_script.sms
    if "{LINK_TO_WEBAPP}" in text and webapp_link:
        text = text.replace("{LINK_TO_WEBAPP}", webapp_link)
    return text


def format_sse(data: dict) -> str:
    """Format data as Server-Sent Event."""
    return f"data: {json.dumps(data)}\n\n"

async def generate_stream(request: ChatRequest) -> AsyncGenerator:

    """Stream chat response with escalation detection.

        Yields SSE events:
        1. metadata - contains should_escalate flag
        2. token - streamed response content
        3. end - signals completion"""

    graph_config = {"configurable": {"thread_id": request.thread_id}}
    input_state = create_state_from_chat_request(request)

    escalation_detected: bool = False
    web_oos_llm_streamed: bool = False
    sms_oos_llm_streamed: bool = False

    try:
        graph = await get_graph()

        async for event in traced_astream_events(graph, input_state, graph_config, version="v2"):
            schedule_langgraph_respond_node_for_annotation_queue(
                config.LANGSMITH_ANNOTATION_QUEUE_ID, event
            )

            event_type = event.get('event')
            node_name = event.get('name')
            metadata = event.get('metadata', {})
            langgraph_node = metadata.get('langgraph_node')

            if event_type == "on_chain_stream":

                if langgraph_node in ("web_escalation_request_respond", "sms_escalation_request_respond"):
                    escalation_detected = True

            # Stream tokens from LLM responses - check langgraph_node in metadata
            if event_type == "on_chat_model_stream":
                # The actual node name is in metadata['langgraph_node'], not in 'name'
                if langgraph_node in _STREAM_TOKEN_LANGGRAPH_NODES:
                    chunk = event.get('data', {}).get('chunk')
                    if chunk and hasattr(chunk, 'content') and chunk.content:
                        content_items = chunk.content
                        if content_items and len(content_items) > 0:
                            content = content_items[0]
                            if isinstance(content, dict) and content.get('type') == 'text':
                                if langgraph_node == "web_out_of_scope_respond":
                                    web_oos_llm_streamed = True
                                elif langgraph_node == "sms_out_of_scope_respond":
                                    sms_oos_llm_streamed = True
                                token = TokenEvent(content=content['text'])
                                yield format_sse(token.model_dump())

            if event_type == "on_chain_end":

                # Stream from static message nodes
                static_nodes = (
                    "sms_escalation_request_respond",
                    "web_escalation_request_respond",
                    "sms_message_post_script_respond",
                )
                oos_static_fallback = (
                    (node_name == "web_out_of_scope_respond" and not web_oos_llm_streamed)
                    or (node_name == "sms_out_of_scope_respond" and not sms_oos_llm_streamed)
                )
                if node_name in static_nodes or oos_static_fallback:
                    output = event.get('data', {}).get('output', {})
                    if isinstance(output, dict) and output.get('messages'):
                        messages = output['messages']
                        if messages and len(messages) > 0:
                            message = messages[0]
                            if hasattr(message, 'content'):
                                content = message.content
                                if isinstance(content, list) and len(content) > 0:
                                    text = content[0].get('text', '') if isinstance(content[0], dict) else ''
                                elif isinstance(content, str):
                                    text = content
                                else:
                                    text = ''

                                if text:
                                    token = TokenEvent(content=text)
                                    yield format_sse(token.model_dump())


        if escalation_detected:
            escalation_event = EscalationEvent(should_escalate=escalation_detected)
            yield format_sse(escalation_event.model_dump())

        end = EndEvent()
        yield format_sse(end.model_dump())

    except Exception as e:
        error = ErrorEvent(message=str(e))
        print(error)
        yield format_sse(error.model_dump())


def _extract_text_from_chat_model_chunk(chunk: Any) -> str:
    """Extract text from an on_chat_model_stream chunk (AIMessageChunk).

    Uses ``message_content_str_stream_chunk`` (no per-chunk ``strip()``) so spaces at chunk
    boundaries are preserved when the client concatenates deltas.
    """
    if not chunk:
        return ""
    return message_content_str_stream_chunk(chunk) or ""


def _extract_text_from_chunk(chunk: dict | Any) -> str:
    """Extract user-visible assistant text from a LangGraph chain_stream chunk.

    For tool-using nodes (e.g. sms_out_of_scope_respond), ``messages`` may list the tool-call turn
    first (often no user text). Prefer the last AIMessage with non-empty text.
    """
    if not isinstance(chunk, dict) or not chunk.get("messages"):
        return ""
    for msg in reversed(chunk["messages"]):
        if isinstance(msg, AIMessage):
            t = message_content_str(msg).strip()
            if t:
                return t
    return ""


def _assistant_text_from_output_messages(msgs: Any) -> str:
    """Last non-empty AIMessage text from a node's output ``messages`` list (e.g. on_chain_end)."""
    if not isinstance(msgs, list) or not msgs:
        return ""
    for msg in reversed(msgs):
        if isinstance(msg, AIMessage):
            t = message_content_str(msg).strip()
            if t:
                return t
    return ""


async def generate_stream_events(request: ChatRequest) -> AsyncGenerator[dict[str, Any], None]:
    """
    Yield events for WebSocket: token (message content), optional static (SMS in_scope post_script only),
    escalation flag (should_escalate true/false), then end.

    LLM ``on_chat_model_stream`` events are only forwarded when ``metadata.langgraph_node`` is a respond
    node (see ``_STREAM_TOKEN_LANGGRAPH_NODES``), so intent routers and other internal models never leak
    into token payloads.

    - in_scope SMS: token + static (post_script) + {type: "escalation", should_escalate: false} + end
    - in_scope web: token + {type: "escalation", should_escalate: false} + end (no static post_script)
    - out_of_scope: token (streamed out-of-scope LLM reply, or static fallback) + {type: "escalation", should_escalate: false} + end (no post_script)
    - escalation: token (escalation static message) + {type: "escalation", should_escalate: true} + end (no post_script)
    """
    graph_config = {"configurable": {"thread_id": request.thread_id}}
    input_state = create_state_from_chat_request(request)
    response_path: str = "in_scope"  # "in_scope" | "escalation" | "out_of_scope"
    # Once we see content from post_validate / escalation / out_of_scope, stop forwarding LLM tokens
    # (avoids sending guardrail-internal LLM stream; respond-node tokens are sent before this)
    content_stream_done = False
    web_oos_chat_streamed: bool = False
    sms_oos_chat_streamed: bool = False

    try:
        graph = await get_graph()
        async for event in traced_astream_events(graph, input_state, graph_config, version="v2"):
            schedule_langgraph_respond_node_for_annotation_queue(
                config.LANGSMITH_ANNOTATION_QUEUE_ID, event
            )
            event_type = event.get("event")
            node_name = event.get("name")
            metadata = event.get("metadata", {})

            if event_type == "on_chat_model_stream" and not content_stream_done:
                lg = metadata.get("langgraph_node")
                if lg not in _STREAM_TOKEN_LANGGRAPH_NODES:
                    continue
                chunk = event.get("data", {}).get("chunk")
                text = _extract_text_from_chat_model_chunk(chunk)
                if text:
                    if lg == "web_out_of_scope_respond":
                        web_oos_chat_streamed = True
                    elif lg == "sms_out_of_scope_respond":
                        sms_oos_chat_streamed = True
                    yield {"type": "token", "content": text}
                continue

            if event_type != "on_chain_stream":
                continue

            chunk = event.get("data", {}).get("chunk", {})
            text = _extract_text_from_chunk(chunk)

                # Do not yield content here: we already streamed tokens from the respond node
            if node_name in ("web_escalation_request_respond", "sms_escalation_request_respond"):
                response_path = "escalation"
                if text:
                    yield {"type": "token", "content": text}
            elif node_name in ("web_out_of_scope_respond", "sms_out_of_scope_respond"):
                response_path = "out_of_scope"
                if text and (
                    (node_name == "web_out_of_scope_respond" and not web_oos_chat_streamed)
                    or (node_name == "sms_out_of_scope_respond" and not sms_oos_chat_streamed)
                ):
                    yield {"type": "token", "content": text}

        if response_path == "in_scope" and request.channel == Channel.SMS:
            static_text = get_message_post_script_for_sms(
                getattr(request, "webapp_link", "") or "",
            )
            yield {"type": "static", "content": static_text}

        yield {"type": "escalation", "should_escalate": response_path == "escalation"}
        yield {"type": "end", "content": ""}
    except Exception as e:
        yield {"type": "error", "content": str(e)}
        yield {"type": "escalation", "should_escalate": False}
        yield {"type": "end", "content": ""}


async def get_message_history(
    thread_id: str,
) -> list[tuple[AnyMessage, str | None]]:
    """Load message history for a thread with checkpoint_id per message.

    Iterates state history (newest snapshot first). Messages that first appear in a
    given snapshot are assigned that snapshot's configurable['checkpoint_id'].
    Returns list of (message, checkpoint_id) in chronological order (oldest first).
    checkpoint_id may be None for a snapshot if not present (fallback used in caller).
    """
    graph = await get_graph()
    graph_config = {"configurable": {"thread_id": thread_id}}
    history = graph.aget_state_history(graph_config)

    snapshots: list[tuple[str | None, list[AnyMessage]]] = []
    async for snapshot in history:
        configurable = (snapshot.config or {}).get("configurable") or {}
        checkpoint_id: str | None = configurable.get("checkpoint_id")
        messages = snapshot.values.get("messages") or []
        snapshots.append((checkpoint_id, messages))

    if not snapshots:
        return []

    # Newest snapshot first. Messages added at step i are snapshot[i].messages[len(snapshot[i+1].messages):].
    # Use checkpoint_id for the first message at each step; use None for others so fallback gives unique ids.
    ordered: list[tuple[AnyMessage, str | None]] = []
    for i in range(len(snapshots)):
        cid, msgs = snapshots[i]
        prev_len = len(snapshots[i + 1][1]) if i + 1 < len(snapshots) else 0
        for k, j in enumerate(range(prev_len, len(msgs))):
            # One message per step gets checkpoint_id; rest get None to avoid duplicate ids
            use_cid = cid if k == 0 else None
            ordered.append((msgs[j], use_cid))
    # Reverse so chronological (oldest first)
    ordered.reverse()
    return ordered


@traceable(name="chat_sms_invoke", run_type="chain")
async def chat_sms_invoke(request: SmsChatRequest) -> str:
    """Run graph for SMS chat via stream events and return the full response text.

    Reuses the same streaming logic as generate_stream_events: collect content from
    on_chat_model_stream (sms_respond) and on_chain_stream (static SMS nodes). The graph
    substitutes {LINK_TO_WEBAPP} in static messages at execution time. Returns the entire
    AI message plus static post_script in one string for the REST response.

    For in-scope messages the graph goes sms_respond -> END (no post_script node), so we
    manually append the SMS post_script here with \\n\\n between AI and static. This is not written to checkpoint
    state, so chat history does not contain duplicate static post_script messages.
    """
    graph_config = {"configurable": {"thread_id": request.thread_id}}
    input_state = create_state_from_sms_request(request)
    ai_response_parts: list[str] = []
    static_parts: list[str] = []
    # Track which static node ran so we only append post_script for in-scope (no escalation/oos).
    static_from_escalation_or_oos = False
    sms_oos_stream_chunks = 0
    sms_oos_chain_end_backup: str = ""

    try:
        graph = await get_graph()
        async for event in traced_astream_events(graph, input_state, graph_config, version="v2"):
            schedule_langgraph_respond_node_for_annotation_queue(
                config.LANGSMITH_ANNOTATION_QUEUE_ID, event
            )
            event_type = event.get("event")
            node_name = event.get("name")
            metadata = event.get("metadata", {})

            if event_type == "on_chain_end":
                lg_node = metadata.get("langgraph_node") or node_name
                if lg_node == "sms_out_of_scope_respond":
                    output = event.get("data", {}).get("output") or {}
                    omsgs = output.get("messages") if isinstance(output, dict) else None
                    t_end = _assistant_text_from_output_messages(omsgs)
                    if t_end:
                        sms_oos_chain_end_backup = t_end
                continue

            if event_type == "on_chat_model_stream":
                langgraph_node = metadata.get("langgraph_node")
                chunk = event.get("data", {}).get("chunk")
                text = _extract_text_from_chat_model_chunk(chunk)
                if langgraph_node == "sms_respond":
                    if text:
                        ai_response_parts.append(text)
                elif langgraph_node == "sms_out_of_scope_respond":
                    if text:
                        ai_response_parts.append(text)
                        sms_oos_stream_chunks += 1
                    static_from_escalation_or_oos = True
                continue

            if event_type != "on_chain_stream":
                continue

            chunk = event.get("data", {}).get("chunk", {})
            text = _extract_text_from_chunk(chunk)
            if not text:
                continue

            if node_name == "sms_escalation_request_respond":
                static_parts.append(text)
                static_from_escalation_or_oos = True
            elif node_name == "sms_out_of_scope_respond":
                if sms_oos_stream_chunks == 0:
                    static_parts.append(text)
                static_from_escalation_or_oos = True
            elif node_name == "sms_message_post_script_respond":
                static_parts.append(text)

        if (
            static_from_escalation_or_oos
            and sms_oos_stream_chunks == 0
            and sms_oos_chain_end_backup
            and not ai_response_parts
            and not static_parts
        ):
            ai_response_parts.append(sms_oos_chain_end_backup)

        ai_response = "".join(ai_response_parts).strip() if ai_response_parts else ""
        # In-scope: we have AI content and did not run escalation/oos. Graph does not run
        # sms_message_post_script_respond for in-scope, so append post_script here (not in state).
        # In order to append static post_script message in the single API response.
        if ai_response and not static_from_escalation_or_oos:
            post_script = get_message_post_script_for_sms(request.webapp_link or "")
            return f"{ai_response}\n\n\n\n{post_script}"
        all_parts = [ai_response, *static_parts]
        out = "\n\n".join(p for p in all_parts if p)
        return out
    except Exception:
        raise


async def summarize_thread(thread_id: str, human_messages: list[HumanConversation] | None = None) -> str:
    """Generate thread summary from message history and optional patient–operator messages.

    When ``LANGSMITH_ANNOTATION_QUEUE_ID`` is set, the ``summarize`` LangGraph node run is enqueued
    for human review (see ``run_thread_summarize``). LangSmith tracing still applies when enabled.
    """
    jinja_env = JinjaEnvironments.thread
    template = jinja_env.get_template("chat_history.jinja")
    message_history_with_ids = await get_message_history(thread_id)
    message_history = [msg for msg, _ in message_history_with_ids]

    # Combine thread history (patient–AI) with optional patient–operator messages for a single turn-based conversation
    combined_history: list[Any] = list(message_history)
    if human_messages:
        for m in human_messages:
            combined_history.append(SimpleNamespace(type=m.type, content=m.content))

    rendered_conversation = template.render(history=combined_history)

    messages = [
        SystemMessage(prompts.thread_summary.system),
        HumanMessage(rendered_conversation),
    ]

    return await run_thread_summarize(messages, config={})

@router.post("/thread/connect", response_class=JSONResponse)
async def session_connect(request: SessionConnectRequest) -> dict:
    """Start LLM WebSocket client for the given thread_id (idempotent per thread). Called by ws_server when FE requests connection."""
    from applib.ws_client import start_connection

    if not request.thread_id or not request.thread_id.strip():
        raise HTTPException(status_code=400, detail="thread_id is required")
    if not config.WS_SERVER_URL:
        raise HTTPException(status_code=503, detail="WS_SERVER_URL not configured")

    started = await start_connection(request.thread_id.strip())
    return {"status": "connected", "thread_id": request.thread_id.strip()}


@router.post("/thread/disconnect", response_class=JSONResponse)
async def session_disconnect(request: SessionConnectRequest) -> dict:
    """Disconnect LLM WebSocket client for the given thread_id. Called by ws_server when operator joins (same session_id) so the patient's LLM session is closed."""
    from applib.ws_client import stop_connection

    if not request.thread_id or not request.thread_id.strip():
        raise HTTPException(status_code=400, detail="thread_id is required")

    stopped = await stop_connection(request.thread_id.strip())
    return {"status": "disconnected", "thread_id": request.thread_id.strip(), "was_connected": stopped}

@router.post("/thread/summarize", response_class=JSONResponse)
async def summarize(request: SummarizeRequest) -> dict:
    return {
        "thread_id": request.thread_id,
        "summary": await summarize_thread(request.thread_id, human_messages=request.messages),
    }

def _stable_message_id(thread_id: str, index: int, content: str) -> str:
    """Return a deterministic id for a message that has no id (e.g. from older checkpoints).
    Same (thread_id, index, content) always yields the same id so thread history is stable across calls.
    """
    raw = f"{thread_id}:{index}:{content}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _message_to_history_item(
    msg: AnyMessage,
    previous_id: str | None,
    *,
    message_id: str | None = None,
    thread_id: str = "",
    index: int = 0,
) -> dict[str, Any]:
    """Format a LangChain message to spec: type, content, id, sent_at, read_at, previous_message_id.
    Prefers message_id (e.g. checkpoint_id from state history); else message.id; else deterministic
    id from (thread_id, index, content) so IDs are stable across repeated /thread/history calls.
    """
    msg_type = "patient" if msg.type == "human" else "ai"
    content = message_content_str(msg)
    msg_id = message_id or getattr(msg, "id", None)
    if not msg_id:
        msg_id = _stable_message_id(thread_id, index, content)
    # Prefer timestamp from message additional_kwargs (for thread history), else snapshot
    ts = getattr(msg, "additional_kwargs", None) or {}
    timestamp = (ts.get("timestamp") if isinstance(ts, dict) else None)
    return {
        "type": msg_type,
        "content": content,
        "id": msg_id,
        "sent_at": timestamp,
        "read_at": timestamp,
        "previous_message_id": previous_id,
    }


@router.post("/thread/history", response_class=JSONResponse)
async def thread_history(request: ThreadHistoryRequest) -> dict:
    history = await get_message_history(request.thread_id)
    previous_id: str | None = None
    last_timestamp: str | None = None
    messages: list[dict[str, Any]] = []
    for index, (msg, checkpoint_id) in enumerate(history):
        # Skip tool messages so thread history only shows patient/ai (no internal tool results)
        if getattr(msg, "type", None) == "tool":
            continue
        item = _message_to_history_item(
            msg,
            previous_id,
            message_id=checkpoint_id,
            thread_id=request.thread_id,
            index=index,
        )
        # Fallback for AI messages without timestamp (e.g. from older checkpoints): use previous message's time
        if item["type"] == "ai" and item["sent_at"] is None and last_timestamp is not None:
            item["sent_at"] = last_timestamp
            item["read_at"] = last_timestamp
        if item["sent_at"] is not None:
            last_timestamp = item["sent_at"]
        messages.append(item)
        previous_id = item["id"]
    return {"thread_id": request.thread_id, "messages": messages}


@router.post("/chat/sms", response_class=JSONResponse)
async def chat_sms(request: SmsChatRequest) -> dict:
    """SMS chat: single request/response. Request: message, thread_id, invoice optional. Response: message, thread_id."""
    response_text = await chat_sms_invoke(request)
    return {"message": response_text, "thread_id": request.thread_id}


@router.post("/chat/stream")
def stream_chat(request: ChatRequest) -> StreamingResponse:
    """Stream a chat response with escalation detection.

        Response: Server-Sent Events stream with:
        - escalation event: {event: "escalation", should_escalate: bool}
        - token events: {event: "token", content: str}
        - end event: {event: "end"}
        """
    return StreamingResponse(
        generate_stream(request),
        media_type="text/event-stream",
        headers={
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no'
        }
    )
