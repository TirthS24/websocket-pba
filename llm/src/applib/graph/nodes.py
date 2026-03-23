from applib.code_guidance import add_guidance_to_claim_adjustments
from applib.config import config as secret_config
from applib.graph.structured_outputs import SmsIntentClassification, WebIntentClassification
from applib.graph.guardrails import get_guardrail_graph, GuardrailState
from applib.graph.tools import create_get_payment_link_tool
from applib.helpers import get_utc_now, message_content_str
from applib.llms import get_bedrock_converse_model
from applib.prompts import prompts
from applib.prompts.templates import JinjaEnvironments
from applib.state import State
from applib.textcontent import static_messages, structured_outputs
from applib.types import Channel, SmsIntent, WebIntent
from functools import partial
from langchain_aws import ChatBedrockConverse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import StateGraph, START, END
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
    """
    result = []
    for msg in messages:
        if isinstance(msg, ToolMessage):
            continue
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            continue
        result.append(msg)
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
#         fallback = static_messages.out_of_scope.sms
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
#         fallback = static_messages.out_of_scope.web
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


async def _invoke_llm_with_tool_handling(
    llm, messages: list, tool, *, config: RunnableConfig | None = None
) -> tuple[AIMessage, list]:
    """Invoke the LLM; if it returns tool_calls, run the tool and re-invoke until we get a final reply.

    Returns (final_response, messages_to_append). messages_to_append always includes the full chain
    (every AIMessage with tool_calls, their ToolMessages, and the final AIMessage) so that Bedrock
    never sees tool_use without an immediate tool_result in the next message.

    Pass config so that callbacks (e.g. LLMAnnotationCallbackHandler) receive on_llm_end.
    """
    invoke_kw = {"config": config} if config is not None else {}
    response = await llm.ainvoke(messages, **invoke_kw)
    messages_to_append: list = []
    while getattr(response, "tool_calls", None):
        messages_to_append.append(_wrap_ai_message(response))
        for tc in response.tool_calls:
            args = tc.get("args") or {}
            result = tool.invoke(args)
            messages_to_append.append(
                ToolMessage(content=str(result), tool_call_id=tc["id"])
            )
        response = await llm.ainvoke(messages + messages_to_append, **invoke_kw)
    messages_to_append.append(_wrap_ai_message(response))
    return response, messages_to_append


async def sms_respond(state: State, config: RunnableConfig) -> dict:
    try:
        get_payment_link_tool = create_get_payment_link_tool(state)
        llm = (
            get_bedrock_converse_model(model_id=secret_config.BEDROCK_MODEL_ID_SMS_RESPOND)
            .bind_tools([get_payment_link_tool])
        )

        system_content = [
            {'type': 'text', 'text': prompts.respond.sms.system},
            ChatBedrockConverse.create_cache_point()
        ]

        messages = [
            SystemMessage(content=system_content),
            *state['messages'][-10:]
            ]

        response, messages_to_append = await _invoke_llm_with_tool_handling(
            llm, messages, get_payment_link_tool, config=config
        )
        return {"messages": messages_to_append}

    except Exception as e:
        logger.warning("SMS respond failed, falling back to out_of_scope: %s", e, exc_info=True)
        fallback = static_messages.out_of_scope.sms
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": fallback}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
        }



async def web_respond(state: State, config: RunnableConfig) -> dict:
    try:
        get_payment_link_tool = create_get_payment_link_tool(state)
        llm = (
            get_bedrock_converse_model(model_id=secret_config.BEDROCK_MODEL_ID_WEB_RESPOND)
            .bind_tools([get_payment_link_tool])
        )

        system_content = [
            {'type': 'text', 'text': prompts.respond.web.system},
            ChatBedrockConverse.create_cache_point(),
        ]

        if state.get("invoice") is not None:

            for claim in state['invoice'].claims:
                add_guidance_to_claim_adjustments(claim)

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
            *state['messages'][-10:]
        ]

        response, messages_to_append = await _invoke_llm_with_tool_handling(
            llm, messages, get_payment_link_tool, config=config
        )
        return {"messages": messages_to_append}

    except Exception as e:
        logger.warning("Web respond failed, falling back to out_of_scope: %s", e, exc_info=True)
        fallback = static_messages.out_of_scope.web
        return {
            "messages": [AIMessage(content=[{"type": "text", "text": fallback}], id=str(uuid.uuid4()), additional_kwargs={"timestamp": get_utc_now()})],
        }

def _out_of_scope_fallback_for_channel(channel: Channel) -> str:
    """Return the out_of_scope static message for the given channel."""
    return static_messages.out_of_scope.sms if channel == Channel.SMS else static_messages.out_of_scope.web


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

async def sms_out_of_scope_respond(state: State) -> dict:
    static_message = (
        static_messages
        .out_of_scope.sms
        .format(LINK_TO_WEBAPP=state.get('webapp_link', ''))
    )
    return await _static_respond(state, static_message)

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

web_out_of_scope_respond = partial(_static_respond, static_message=static_messages.out_of_scope.web)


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
    """Run thread-summarize graph. Caller may pass empty config; POST /thread/summarize does not use the annotation queue."""
    graph = get_thread_summarize_graph()
    state = {"messages": messages}
    result = await graph.ainvoke(state, config=config)
    return result.get("summary", "")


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
