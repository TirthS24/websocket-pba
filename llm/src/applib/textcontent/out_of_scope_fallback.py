"""User-facing fallback when out-of-scope or respond LLM paths fail.

Sourced from the former appdata/static_messages/out_of_scope/*.txt (removed).
"""

OUT_OF_SCOPE_FALLBACK_WEB = """I'm here to help with medical billing and insurance questions related to your care.

I can explain insurance terms, how a visit was processed, or help clarify your bill.

If you have a question along those lines, feel free to ask."""

OUT_OF_SCOPE_FALLBACK_SMS_TEMPLATE = """I'm sorry, I can't answer that, I can help with general billing and insurance questions by text.

To review details from a specific visit, please continue securely here:

{LINK_TO_WEBAPP}"""
