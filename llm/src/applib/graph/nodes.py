from applib.code_guidance import add_guidance_to_claim_adjustments, apply_no_edi_code_guidance_fallback
from applib.config import config as secret_config
from applib.graph.structured_outputs import SmsIntentClassification, WebIntentClassification
from applib.graph.guardrails import get_guardrail_graph, GuardrailState
from applib.graph.tools import create_get_payment_link_tool, create_get_webapp_link_tool_sms
from applib.helpers import get_utc_now, message_content_str
from applib.llms import get_bedrock_converse_model
from applib.prompts import prompts
from applib.prompts.templates import JinjaEnvironments
from applib.state import State
from applib.textcontent import static_messages, structured_outputs
from applib.textcontent.out_of_scope_fallback import (
    OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE,
    OUT_OF_SCOPE_FALLBACK_WEB,
)
from applib.graph.tracing import (
    schedule_langgraph_respond_node_for_annotation_queue,
    traced_astream_events,
)
from applib.types import Channel, SmsIntent, WebIntent
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph, START, END
from collections.abc import Sequence
from typing import Any
from typing_extensions import NotRequired, TypedDict
import logging
import uuid

logger = logging.getLogger(__name__)


def _messages_safe_for_bedrock(messages: list) -> list:
    """Return a subset of messages safe for Bedrock Converse: no tool_use without tool_result.

    Bedrock requires every tool_use block to be immediately followed by a tool_result in the
    message list. The intent router does not need tool messages or assistant turns that only
    contain tool_calls, so we drop those to avoid ValidationException when the last N messages
    contain an AIMessage with tool_calls but not the following ToolMessage(s).

    Converse also requires the conversation (non-system turns) to start with a **user** message.
    A sliding window ``messages[-N:]`` often begins with an assistant reply; strip leading
    assistant turns after the filter above. If nothing remains, reuse the last HumanMessage
    from the window or send a minimal user placeholder (see langchain-aws empty-content fixes).
    """
    result = []
    for msg in messages:
        if isinstance(msg, ToolMessage):
            continue
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            continue
        result.append(msg)
    while result and isinstance(result[0], AIMessage):
        result = result[1:]
    if not result:
        for msg in reversed(messages):
            if isinstance(msg, HumanMessage):
                return [msg]
        return [HumanMessage(content=".")]
    return result


async def passthrough(state: State) -> dict:
    """Passthrough serves as target node"""
    return {}

async def channel_router(state: State) -> Channel:
    return Channel(state['channel'])


# def _should_run_guardrail(state: State) -> str:
#     """Route after respond node: run guardrail (post_validate) only if response was AI-generated."""
#     if state.get("pending_ai_message") is not None:
#         return "sms_post_validate" if state["channel"] == Channel.SMS else "web_post_validate"
#     # SMS may append post_script; web has no post_script node (finish after append or validate).
#     return "sms_message_post_script_respond" if state["channel"] == Channel.SMS else "web_append_ai_no_guardrail"

async def sms_intent_router(state: State, config: RunnableConfig) -> SmsIntent:
    try:
        llm = (
            get_bedrock_converse_model(model_id=secret_config.BEDROCK_MODEL_ID_SMS_ROUTER)
            .with_structured_output(SmsIntentClassification)
        )

        system_content = [
            {'type': 'text', 'text': prompts.intent_router.sms.system},
            ChatBedrockConverse.create_cache_point()
        ]

        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state['messages'][-3:]),
        ]

        response: SmsIntentClassification = await llm.ainvoke(messages, config=config)
        return SmsIntent(response.intent)

    except Exception as e:
        logger.warning("SMS intent router failed, falling back to out_of_scope: %s", e, exc_info=True)
        return SmsIntent.OUT_OF_SCOPE


async def web_intent_router(state: State, config: RunnableConfig) -> WebIntent:
    try:
        llm = (
            get_bedrock_converse_model(model_id=secret_config.BEDROCK_MODEL_ID_WEB_ROUTER)
            .with_structured_output(WebIntentClassification)
        )
        system_content = [
            {'type': 'text', 'text': prompts.intent_router.web.system},
            ChatBedrockConverse.create_cache_point()
        ]

        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state['messages'][-3:]),
        ]

        response: WebIntentClassification = await llm.ainvoke(messages, config=config)
        return WebIntent(response.intent)

    except Exception as e:
        logger.warning("Web intent router failed, falling back to out_of_scope: %s", e, exc_info=True)
        return WebIntent.OUT_OF_SCOPE


# def _build_respond_system_content(base_system: str, state: State) -> str:
#     """Build system message: base prompt + invoice context when present (state only; not in message history)."""
#     parts = [base_system]
#     invoice = state.get("invoice")
#     if invoice is not None:
#         parts.append("\n\n---\nInvoice context (use this to answer questions about the bill; do not make up figures):\n")
#         parts.append(format_invoice_for_context(invoice))
#     return "\n".join(parts)


# async def sms_respond(state: State) -> dict:
#     """Generate AI response and store in pending_ai_message; post_validate will append a single message."""
#     try:
#         llm = get_bedrock_converse_model(model_id=config.BEDROCK_MODEL_ID_SMS_RESPOND)
#         system_content = _build_respond_system_content(prompts.respond.sms.system, state)
#         messages = [
#             SystemMessage(content=system_content),
#             *state["messages"][-10:],
#         ]
#         response = await llm.ainvoke(messages)
#         return {"pending_ai_message": response}
#     except Exception as e:
#         logger.warning("SMS respond failed, falling back to out_of_scope: %s", e, exc_info=True)
#         fallback = OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE.format(LINK_TO_WEBAPP=state.get("webapp_link", ""))
#         return {
#             "messages": [AIMessage(content=[{"type": "text", "text": fallback}])],
#             "pending_ai_message": None,
#         }
#
#
# async def web_respond(state: State) -> dict:
#     """Generate AI response and store in pending_ai_message; post_validate will append a single message."""
#     try:
#         llm = get_bedrock_converse_model(model_id=config.BEDROCK_MODEL_ID_WEB_RESPOND)
#         system_content = _build_respond_system_content(prompts.respond.web.system, state)
#         messages = [
#             SystemMessage(content=system_content),
#             *state["messages"][-10:],
#         ]
#         response = await llm.ainvoke(messages)
#         return {"pending_ai_message": response}
#     except Exception as e:
#         logger.warning("Web respond failed, falling back to out_of_scope: %s", e, exc_info=True)
#         fallback = OUT_OF_SCOPE_FALLBACK_WEB
#         return {
#             "messages": [AIMessage(content=[{"type": "text", "text": fallback}])],
#             "pending_ai_message": None,
#         }


def _wrap_ai_message(response: AIMessage) -> AIMessage:
    """Build an AIMessage from the LLM response with id and timestamp for state."""
    return AIMessage(
        content=response.content,
        tool_calls=getattr(response, "tool_calls", None),
        id=str(uuid.uuid4()),
        additional_kwargs={"timestamp": get_utc_now()},
    )


def _ensure_sms_body_includes_webapp_link(body: str, webapp_link: str) -> str:
    """If we have a portal URL and the SMS does not contain it, append it (hard guarantee)."""
    link = (webapp_link or "").strip()
    if not link:
        return body
    if link in body:
        return body
    trimmed = body.strip()
    return f"{trimmed}\n\n{link}" if trimmed else link


def _accumulated_chunk_to_ai_message(acc: Any) -> AIMessage:
    """Turn the final merged stream chunk into an AIMessage for tool-loop checks."""
    if acc is None:
        return AIMessage(content="")
    if isinstance(acc, AIMessage):
        return acc
    tool_calls = getattr(acc, "tool_calls", None)
    if tool_calls == []:
        tool_calls = None
    return AIMessage(
        content=getattr(acc, "content", "") or "",
        tool_calls=tool_calls,
        additional_kwargs=getattr(acc, "additional_kwargs", None) or {},
        response_metadata=getattr(acc, "response_metadata", None) or {},
    )


async def _astream_accumulate_to_ai_message(
    llm, messages: list, *, config: RunnableConfig | None = None
) -> AIMessage:
    """Stream from the chat model and merge chunks so parent graph emits on_chat_model_stream.

    Using ainvoke inside LangGraph nodes buffers the full completion; many providers (e.g. Bedrock
    Nova) then surface a single chunk to clients. astream forwards incremental tokens to callbacks.
    """
    invoke_kw = {"config": config} if config is not None else {}
    acc = None
    chunk_count = 0
    async for chunk in llm.astream(messages, **invoke_kw):
        chunk_count += 1
        acc = chunk if acc is None else acc + chunk
    if acc is None:
        logger.warning(
            "LLM astream produced no chunks (messages_len=%s); returning empty assistant message.",
            len(messages),
        )
        return AIMessage(content="")
    result = _accumulated_chunk_to_ai_message(acc)
    logger.debug(
        "LLM astream done: chunks=%s has_tool_calls=%s content_preview=%r",
        chunk_count,
        bool(getattr(result, "tool_calls", None)),
        (message_content_str(result) or "")[:120],
    )
    return result


async def _invoke_llm_with_tool_handling(
    chat_model: ChatBedrockConverse,
    messages: list,
    tools: Any,
    *,
    config: RunnableConfig | None = None,
    first_turn_tool_choice: str | None = None,
) -> tuple[AIMessage, list]:
    """Stream-invoke the LLM; if it returns tool_calls, run matching tool(s) and re-invoke until done.

    Pass an **unbound** ``ChatBedrockConverse``; tools are bound here. ``first_turn_tool_choice`` (e.g.
    ``\"any\"``) applies only to the first model call so Bedrock must use a tool once, then defaults
    to auto for follow-up turns.

    Uses astream so graph.astream_events surfaces on_chat_model_stream for SSE/WS.
    """
    if messages and isinstance(messages[0], SystemMessage):
        messages = [messages[0], *_messages_safe_for_bedrock(messages[1:])]

    if isinstance(tools, Sequence) and not isinstance(tools, (str, bytes)):
        tool_list = list(tools)
    else:
        tool_list = [tools]
    tool_by_name = {t.name: t for t in tool_list}

    def _bind_llm(*, tool_choice: str | None) -> Any:
        if tool_choice:
            return chat_model.bind_tools(tool_list, tool_choice=tool_choice)
        return chat_model.bind_tools(tool_list)

    llm = (
        _bind_llm(tool_choice=first_turn_tool_choice)
        if first_turn_tool_choice
        else _bind_llm(tool_choice=None)
    )
    response = await _astream_accumulate_to_ai_message(llm, messages, config=config)
    messages_to_append: list = []
    while getattr(response, "tool_calls", None):
        messages_to_append.append(_wrap_ai_message(response))
        for tc in response.tool_calls:
            args = tc.get("args") or {}
            name = tc.get("name")
            selected = tool_by_name.get(name) if name else None
            if selected is None:
                known = ", ".join(sorted(tool_by_name)) or "(none)"
                result = f"Unknown tool {name!r}. Available tools: {known}."
            else:
                result = selected.invoke(args)
            messages_to_append.append(
                ToolMessage(content=str(result), tool_call_id=tc["id"])
            )
        llm_follow = _bind_llm(tool_choice=None)
        response = await _astream_accumulate_to_ai_message(
            llm_follow, messages + messages_to_append, config=config
        )
    messages_to_append.append(_wrap_ai_message(response))
    return response, messages_to_append


async def sms_respond(state: State, config: RunnableConfig) -> dict:
    try:
        get_payment_link_tool = create_get_payment_link_tool(state)
        chat_model = get_bedrock_converse_model(
            model_id=secret_config.BEDROCK_MODEL_ID_SMS_RESPOND
        )

        system_content = [
            {'type': 'text', 'text': prompts.respond.sms.system},
            ChatBedrockConverse.create_cache_point()
        ]

        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state["messages"][-10:]),
        ]

        response, messages_to_append = await _invoke_llm_with_tool_handling(
            chat_model, messages, get_payment_link_tool, config=config
        )
        return {"messages": messages_to_append}

    except Exception as e:
        logger.warning("SMS respond failed, falling back to out_of_scope: %s", e, exc_info=True)
        fallback = OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE.format(
            LINK_TO_WEBAPP=state.get("webapp_link", "")
        )
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": fallback}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
        }



async def web_respond(state: State, config: RunnableConfig) -> dict:
    try:
        get_payment_link_tool = create_get_payment_link_tool(state)
        chat_model = get_bedrock_converse_model(
            model_id=secret_config.BEDROCK_MODEL_ID_WEB_RESPOND
        )

        system_content = [
            {'type': 'text', 'text': prompts.respond.web.system},
            ChatBedrockConverse.create_cache_point(),
        ]

        if state.get("invoice") is not None:

            for claim in state['invoice'].claims:
                add_guidance_to_claim_adjustments(claim)
                apply_no_edi_code_guidance_fallback(claim)

            template = JinjaEnvironments.invoice_xml.get_template('invoice.jinja')
            invoice_rendered = template.render(
                invoice=state['invoice'],
                render_patient=True,
                render_practice=True,
                render_payments=True,
                render_services=True,
                render_adjustments=True
            )
            system_content.append({
                'type': 'text',
                'text': f'Invoice Data:\n\n{invoice_rendered}\n</system>'
            })

        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state["messages"][-10:]),
        ]

        response, messages_to_append = await _invoke_llm_with_tool_handling(
            chat_model, messages, get_payment_link_tool, config=config
        )
        return {"messages": messages_to_append}

    except Exception as e:
        logger.warning("Web respond failed, falling back to out_of_scope: %s", e, exc_info=True)
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": OUT_OF_SCOPE_FALLBACK_WEB}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
        }

def _out_of_scope_fallback_for_channel(channel: Channel) -> str:
    """Return out-of-scope fallback copy (SMS template still contains {LINK_TO_WEBAPP})."""
    return OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE if channel == Channel.SMS else OUT_OF_SCOPE_FALLBACK_WEB


# async def post_validate(state: State) -> dict:
#     messages = state["messages"]
#     # Response to validate comes from pending_ai_message (set by respond node); we do not read from messages
#     # so that we append only one AIMessage after validation (avoids duplicate in history).
#     pending = state.get("pending_ai_message")
#     user_query = message_content_str(messages[-1]) if len(messages) >= 1 else ""
#     response_to_check = message_content_str(pending) if pending is not None else ""
#     channel = state["channel"]

#     try:
#         guardrail_graph = await get_guardrail_graph()
#         guardrail_state = GuardrailState(
#             thread_id=state['thread_id'],
#             user_query=user_query,
#             response_to_check=response_to_check,
#             rewrite_attempts=0,
#             max_rewrites=config.MAXIMUM_GUARDRAIL_REWRITES,
#             channel=channel,
#         )

#         # Set recursion_limit as a safety net (max_rewrites * 2 + buffer for evaluation nodes)
#         # This prevents infinite loops even if rewrite_attempts logic fails
#         recursion_limit = (config.MAXIMUM_GUARDRAIL_REWRITES * 2) + 10

#         # CRITICAL: The guardrail subgraph also has a checkpointer, so it needs the same config structure
#         # with 'configurable.thread_id'. Merge in parent config (e.g. callbacks) so guardrail LLM runs
#         # are traced and their parent runs added to the annotation queue.
#         guardrail_config = {
#             **config,
#             'configurable': {'thread_id': state['thread_id']},
#             'recursion_limit': recursion_limit,
#         }
#
#         result = await guardrail_graph.ainvoke(guardrail_state, config=guardrail_config)
#         validated_response = result.get("validated_response", "")
#         return {
#             "messages": [AIMessage(content=[{"type": "text", "text": validated_response}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
#             "pending_ai_message": None,
#         }
#     except Exception as e:
#         logger.warning("Post-validate (guardrail) failed, falling back to out_of_scope: %s", e, exc_info=True)
#         fallback = _out_of_scope_fallback_for_channel(channel)
#         return {
#             "messages": [AIMessage(content=[{"type": "text", "text": fallback}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
#             "pending_ai_message": None,
#         }


# async def append_ai_no_guardrail(state: State) -> dict:
#     """When guardrail is skipped (e.g. static path), append pending_ai_message to messages as-is and clear it."""
#     pending = state.get("pending_ai_message")
#     if pending is None:
#         return {}
#     text = message_content_str(pending)
#     return {
#         "messages": [AIMessage(content=[{"type": "text", "text": text}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
#         "pending_ai_message": None,
#     }


async def _static_respond(state: State, static_message: str) -> dict:
    """Emit a static message as if it were coming from an LLM call.

    Replaces {LINK_TO_WEBAPP} with state.webapp_link when present, so the
    graph emits the final text and no replacement is needed at API response time.

    Args:
        state: The current graph state
        static_message: The static text to emit as an AI response (may contain {LINK_TO_WEBAPP})

    Returns:
        State update with the static message wrapped in an AIMessage
    """
    return {
        "messages": [AIMessage(content=[{"type": "text", "text": static_message}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})]
    }

async def sms_escalation_request_respond(state: State) -> dict:
    static_message = (
        static_messages
        .escalation_request.sms
        .format(LINK_TO_WEBAPP=state.get('webapp_link', ''))
    )
    return await _static_respond(state, static_message)

async def sms_out_of_scope_respond(state: State, config: RunnableConfig) -> dict:
    try:
        webapp_tool = create_get_webapp_link_tool_sms(state)
        chat_model = get_bedrock_converse_model(
            model_id=secret_config.BEDROCK_MODEL_ID_SMS_OUT_OF_SCOPE,
            temperature=0.8, # For more creative verbiage
        )
        system_content = [
            {"type": "text", "text": prompts.out_of_scope.sms.system},
            ChatBedrockConverse.create_cache_point(),
        ]
        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state["messages"][-10:]),
        ]
        logger.info(
            "sms_out_of_scope_respond: invoking OOS model with tool=%s webapp_link_set=%s",
            webapp_tool.name,
            bool((state.get("webapp_link") or "").strip()),
        )
        _response, messages_to_append = await _invoke_llm_with_tool_handling(
            chat_model,
            messages,
            webapp_tool,
            config=config,
            first_turn_tool_choice="any",
        )
        logger.info(
            "sms_out_of_scope_respond: appended_turns=%s",
            len(messages_to_append),
        )
        if messages_to_append:
            last = messages_to_append[-1]
            if isinstance(last, AIMessage):
                text = message_content_str(last)
                logger.info(
                    "sms_out_of_scope_respond: final_assistant_chars=%s preview=%r",
                    len(text),
                    text[:200] if text else "",
                )
                link = state.get("webapp_link") or ""
                if "{LINK_TO_WEBAPP}" in text:
                    text = text.replace("{LINK_TO_WEBAPP}", link)
                text = _ensure_sms_body_includes_webapp_link(text, link)
                if text != message_content_str(last):
                    logger.info(
                        "sms_out_of_scope_respond: ensured webapp URL present in SMS body (append or replace)."
                    )
                    messages_to_append[-1] = AIMessage(
                        content=[{"type": "text", "text": text}],
                        id=last.id,
                        additional_kwargs=last.additional_kwargs,
                    )
        last_msg = messages_to_append[-1] if messages_to_append else None
        final_text = (
            message_content_str(last_msg).strip()
            if isinstance(last_msg, AIMessage)
            else ""
        )
        if not messages_to_append or not final_text:
            logger.warning(
                "sms_out_of_scope_respond: empty model output after tool loop; using SMS fallback copy."
            )
            static_message = OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE.format(
                LINK_TO_WEBAPP=state.get("webapp_link", "")
            )
            return await _static_respond(state, static_message)
        return {"messages": messages_to_append}
    except Exception as e:
        logger.warning(
            "SMS out-of-scope LLM failed, falling back to static message: %s", e, exc_info=True
        )
        static_message = OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE.format(
            LINK_TO_WEBAPP=state.get("webapp_link", "")
        )
        return await _static_respond(state, static_message)


async def web_out_of_scope_respond(state: State, config: RunnableConfig) -> dict:
    try:
        llm = get_bedrock_converse_model(
            model_id=secret_config.BEDROCK_MODEL_ID_WEB_OUT_OF_SCOPE,
            temperature=0.8,    # For more creative verbiage
        )
        system_content = [
            {"type": "text", "text": prompts.out_of_scope.web.system},
            ChatBedrockConverse.create_cache_point(),
        ]
        messages = [
            SystemMessage(content=system_content),
            *_messages_safe_for_bedrock(state["messages"][-10:]),
        ]
        response = await _astream_accumulate_to_ai_message(llm, messages, config=config)
        return {"messages": [_wrap_ai_message(response)]}
    except Exception as e:
        logger.warning(
            "Web out-of-scope LLM failed, falling back to static message: %s", e, exc_info=True
        )
        return await _static_respond(state, OUT_OF_SCOPE_FALLBACK_WEB)


async def sms_message_post_script_respond(state: State) -> dict:
    static_message = (
        static_messages
        .message_post_script.sms
        .format(LINK_TO_WEBAPP=state.get('webapp_link', ''))
    )
    return await _static_respond(state, static_message)

# Fallback when no invoice/practice for escalation "outside hours" message
_DEFAULT_CUSTOMER_SERVICE_HOURS = 'during business hours'

async def web_escalation_request_respond(state: State) -> dict:
    invoice = state.get('invoice')
    practice = invoice.practice if invoice else None
    logger.info(f"practice: {practice}")
    logger.info(f"practice.is_within_timezone: {practice.is_within_timezone}")
    within_timezone = bool(practice and practice.is_within_timezone)

    logger.info(f"static_message: {static_messages.escalation_request.web_within_timezone}")
    if within_timezone:
        static_message = static_messages.escalation_request.web_within_timezone
    else:
        customer_service_hours = practice.hours if practice else _DEFAULT_CUSTOMER_SERVICE_HOURS
        static_message = (
            static_messages.escalation_request.web.format(
                CUSTOMER_SERVICE_HOURS=customer_service_hours
            )
        )
    return await _static_respond(state, static_message)


# --- Thread summary (for POST /thread/summarize); same input/output structure as other nodes for annotation queue ---

class ThreadSummaryState(TypedDict):
    """State for thread-summarize graph. Same pattern as State: input has messages, output has summary (node return value)."""
    messages: list
    summary: NotRequired[str]


async def thread_summarize_node(
    state: ThreadSummaryState,
    config: RunnableConfig,
) -> dict:
    """Single node for thread-summary graph. Input: state with messages. Output: dict with summary (same structure as other LLM nodes)."""
    messages = state["messages"]
    llm = get_bedrock_converse_model(model_id=secret_config.BEDROCK_MODEL_ID_THREAD_SUMMARIZE)
    response = await llm.ainvoke(messages, config=config)
    return {"summary": message_content_str(response)}


def get_thread_summarize_graph_builder() -> StateGraph:
    """Graph with one node for thread summarization. Invoke with config that includes callbacks so the run is added to the annotation queue with same input/output shape as other nodes."""
    builder = StateGraph(ThreadSummaryState)
    builder.add_node("summarize", thread_summarize_node)
    builder.add_edge(START, "summarize")
    builder.add_edge("summarize", END)
    return builder


def get_thread_summarize_graph():
    """Compiled thread-summarize graph. Call ainvoke(state, config=config) with config that includes callbacks so the run appears in the annotation queue."""
    return get_thread_summarize_graph_builder().compile()


async def run_thread_summarize(messages: list, config: RunnableConfig) -> str:
    """Run thread-summarize graph.

    When ``LANGSMITH_ANNOTATION_QUEUE_ID`` is set, uses ``traced_astream_events`` and
    ``schedule_langgraph_respond_node_for_annotation_queue`` on ``on_chain_end`` for the
    ``summarize`` LangGraph node (parent run), same pattern as ``web_respond``—not the
    inner chat-model run. Otherwise uses ``ainvoke`` only.
    """
    graph = get_thread_summarize_graph()
    state = {"messages": messages}
    queue_id = (getattr(secret_config, "LANGSMITH_ANNOTATION_QUEUE_ID", None) or "").strip()
    if not queue_id:
        result = await graph.ainvoke(state, config=config)
        return result.get("summary", "")

    graph_config = config if config is not None else {}
    summary_out = ""
    async for event in traced_astream_events(graph, state, graph_config, version="v2"):
        schedule_langgraph_respond_node_for_annotation_queue(queue_id, event)
        if event.get("event") != "on_chain_end":
            continue
        output = event.get("data", {}).get("output") or {}
        if isinstance(output, dict) and "summary" in output:
            summary_out = output.get("summary") or ""

    return summary_out


def get_graph_builder() -> StateGraph:
    builder = StateGraph(State)

    ### NODES ###

    # passthroughs

    builder.add_node('sms_post_channel_router_passthrough', passthrough)
    builder.add_node('web_post_channel_router_passthrough', passthrough)

    # responders
    builder.add_node('sms_respond', sms_respond)
    builder.add_node('web_respond', web_respond)

    # guardrails
    # builder.add_node('sms_post_validate', post_validate)
    # builder.add_node('web_post_validate', post_validate)
    # builder.add_node('sms_append_ai_no_guardrail', append_ai_no_guardrail)
    # builder.add_node('web_append_ai_no_guardrail', append_ai_no_guardrail)

    # statics
    builder.add_node('sms_escalation_request_respond', sms_escalation_request_respond)
    builder.add_node('web_escalation_request_respond', web_escalation_request_respond)
    builder.add_node('sms_out_of_scope_respond', sms_out_of_scope_respond)
    builder.add_node('web_out_of_scope_respond', web_out_of_scope_respond)
    builder.add_node('sms_message_post_script_respond', sms_message_post_script_respond)

    ### EDGES ###

    # determine channel path

    builder.add_conditional_edges(
        START,
        channel_router,
        {
            Channel.SMS: 'sms_post_channel_router_passthrough',
            Channel.WEB: 'web_post_channel_router_passthrough'
        }
    )


    # SMS path

    builder.add_conditional_edges(
        'sms_post_channel_router_passthrough',
        sms_intent_router,
        {
            SmsIntent.IN_SCOPE: 'sms_respond',
            SmsIntent.ESCALATION: 'sms_escalation_request_respond',
            SmsIntent.OUT_OF_SCOPE: 'sms_out_of_scope_respond'
        }
    )

    # builder.add_conditional_edges(
    #     'sms_respond',
    #     _should_run_guardrail,
    #     {
    #         'sms_post_validate': 'sms_post_validate',
    #         'sms_message_post_script_respond': 'sms_append_ai_no_guardrail',
    #     },
    # )
    # builder.add_edge('sms_post_validate', 'sms_message_post_script_respond')
    # builder.add_edge('sms_append_ai_no_guardrail', 'sms_message_post_script_respond')

    builder.add_edge('sms_respond', END)
    builder.add_edge('sms_escalation_request_respond', END)
    builder.add_edge('sms_out_of_scope_respond', END)
    builder.add_edge('sms_message_post_script_respond', END)

    # Web Path

    builder.add_conditional_edges(
        'web_post_channel_router_passthrough',
        web_intent_router,
        {
            WebIntent.IN_SCOPE: 'web_respond',
            WebIntent.ESCALATION: 'web_escalation_request_respond',
            WebIntent.OUT_OF_SCOPE: 'web_out_of_scope_respond'
        }
    )

    # builder.add_conditional_edges(
    #     'web_respond',
    #     _should_run_guardrail,
    #     {
    #         'web_post_validate': 'web_post_validate',
    #         'web_append_ai_no_guardrail': 'web_append_ai_no_guardrail',
    #     },
    # )
    # builder.add_edge('web_post_validate', END)
    # builder.add_edge('web_append_ai_no_guardrail', END)

    builder.add_edge('web_respond', END)
    builder.add_edge('web_escalation_request_respond', END)
    builder.add_edge('web_out_of_scope_respond', END)

    return builder
