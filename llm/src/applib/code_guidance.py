from applib.config import config
from applib.helpers import load_json
from applib.models.code import CodeGuidance, MedicalCodeGuidance
from applib.models.claim import Adjustment, Claim, NoEdiCodeGuidanceFallback, Service
from collections import defaultdict
from pathlib import Path

_CODE_GUIDANCE_FOLDER: Path = config.APPDATA_FOLDER_PATH / "code_guidance"
_MEDICAL_CODES_FILE: Path = _CODE_GUIDANCE_FOLDER / "medical-codes.json"
_FINANCIAL_EPSILON = 0.01

_NO_EDI_FALLBACK_CONTEXT = (
    "Detailed insurance remittance (X12 835) data is not available for this claim. "
    "Treat only the summary and service-level figures in this invoice as authoritative for amounts. "
    "The excerpts below are generic industry group-level guidance from the billing code reference - not "
    "tied to a specific adjustment reason on this claim—and may help explain typical insurer processing "
    "and network discount (contractual adjustment) concepts when patients ask about insurance or "
    "write-offs on their bill."
)


def _load_code_guidance() -> dict[str, dict[str, CodeGuidance]]:
    d = defaultdict(dict)
    for file in _CODE_GUIDANCE_FOLDER.glob("*.json"):
        if file == _MEDICAL_CODES_FILE:
            continue
        j = load_json(file)
        for group_code, group_map in j.items():
            for reason_code, reason_map in group_map['reason_codes'].items():
                gc = group_code.upper()
                rc = reason_code.upper()

                d[gc][rc] = CodeGuidance(
                    group_code=gc,
                    reason_code=rc,
                    **reason_map
                )
    return d


def _load_group_level_guidance() -> dict[str, CodeGuidance]:
    """Top-level group entries (CO, PR, PI, …) from JSON files, excluding medical-codes.json."""
    result: dict[str, CodeGuidance] = {}
    for file in _CODE_GUIDANCE_FOLDER.glob("*.json"):
        if file == _MEDICAL_CODES_FILE:
            continue
        j = load_json(file)
        for group_code, group_map in j.items():
            if not isinstance(group_map, dict):
                continue
            if not isinstance(group_map.get("reason_codes"), dict):
                continue
            gc = group_code.upper()
            cg = CodeGuidance(
                group_code=gc,
                reason_code="",
                description=group_map.get("description") or None,
                summary=group_map.get("summary") or None,
                provider_action=group_map.get("provider_action") or None,
                patient_action=group_map.get("patient_action") or None,
            )
            if cg.summary or cg.patient_action or cg.description:
                result[gc] = cg
    return result


GROUP_LEVEL_GUIDANCE: dict[str, CodeGuidance] = _load_group_level_guidance()


def get_group_code_guidance(group_code: str) -> CodeGuidance:
    return GROUP_LEVEL_GUIDANCE.get(group_code.upper(), CodeGuidance())


def _guidance_excerpt(cg: CodeGuidance) -> str:
    parts = [p.strip() for p in (cg.summary, cg.patient_action) if p and str(p).strip()]
    return "\n\n".join(parts)


def _effective_insurance_amount(claim: Claim) -> float:
    detail_sum = float(sum(d.insurance for d in (claim.claim_details or [])))
    if claim.total_insurance is None:
        return detail_sum
    return max(float(claim.total_insurance), detail_sum)


def _effective_network_discount(claim: Claim) -> float:
    detail_sum = float(sum(d.network_discount for d in (claim.claim_details or [])))
    if claim.total_network_discount is None:
        return detail_sum
    return max(float(claim.total_network_discount), detail_sum)


def apply_no_edi_code_guidance_fallback(claim: Claim) -> None:
    """Attach generic group-level code guidance when the claim has no edi_mappings but financial signals warrant it."""
    claim.no_edi_code_guidance_fallback = None
    if claim.edi_mappings:
        return
    has_insurance = _effective_insurance_amount(claim) > _FINANCIAL_EPSILON
    has_network = _effective_network_discount(claim) > _FINANCIAL_EPSILON
    if not has_insurance and not has_network:
        return

    co_excerpt = _guidance_excerpt(get_group_code_guidance("CO"))
    pi_excerpt = _guidance_excerpt(get_group_code_guidance("PI"))

    if has_insurance and has_network:
        if not co_excerpt and not pi_excerpt:
            return
        claim.no_edi_code_guidance_fallback = NoEdiCodeGuidanceFallback(
            scenario="insurance_and_network",
            context_note=_NO_EDI_FALLBACK_CONTEXT,
            insurance_related_guidance=pi_excerpt or None,
            network_discount_related_guidance=co_excerpt or None,
        )
    elif has_insurance:
        if not pi_excerpt:
            return
        claim.no_edi_code_guidance_fallback = NoEdiCodeGuidanceFallback(
            scenario="insurance_only",
            context_note=_NO_EDI_FALLBACK_CONTEXT,
            insurance_related_guidance=pi_excerpt,
        )
    else:
        if not co_excerpt:
            return
        claim.no_edi_code_guidance_fallback = NoEdiCodeGuidanceFallback(
            scenario="network_only",
            context_note=_NO_EDI_FALLBACK_CONTEXT,
            network_discount_related_guidance=co_excerpt,
        )


def get_code_guidance(group_code: str = "", reason_code: str = "") -> CodeGuidance:
    gc = group_code.upper()
    rc = reason_code.upper()
    return (
        GUIDANCE_MAP[gc]
        .get(
            rc,
            GUIDANCE_MAP['CARC'].get(rc, CodeGuidance())
        )
    )

GUIDANCE_MAP: dict[str, dict[str, CodeGuidance]] = _load_code_guidance()

def _load_medical_code_guidance() -> dict[str, dict[str, MedicalCodeGuidance]]:
    j = load_json(_MEDICAL_CODES_FILE)
    d: dict[str, dict[str, MedicalCodeGuidance]] = {}
    for category, codes in j.items():
        d[category] = {
            code.upper(): MedicalCodeGuidance(**fields)
            for code, fields in codes.items()
        }
    return d

MEDICAL_CODE_MAP: dict[str, dict[str, MedicalCodeGuidance]] = _load_medical_code_guidance()

def get_medical_code_guidance(category: str, code: str) -> MedicalCodeGuidance | None:
    return MEDICAL_CODE_MAP.get(category, {}).get(code.upper())

def add_medical_code_guidance_to_service(service: Service) -> None:
    """Adds medical code guidance to a service object in-place"""
    guidance = get_medical_code_guidance("cpt", service.service_code)
    if guidance:
        service.medical_code_guidance = guidance

    if service.modifier:
        modifier_guidance = get_medical_code_guidance("modifier", service.modifier)
        if modifier_guidance:
            service.modifier_guidance = modifier_guidance

def add_medical_code_guidance_to_claim(claim: Claim) -> None:
    """Adds medical code guidance to all services on a claim in-place"""
    for claim_835 in claim.edi_mappings:
        for service in claim_835.services:
            add_medical_code_guidance_to_service(service)


def add_guidance_to_adjustment(adjustment: Adjustment) -> None:
    """Adds guidance to an adjustment object in-place"""
    guidance: CodeGuidance = get_code_guidance(group_code=adjustment.group_code, reason_code=adjustment.reason_code)

    if guidance:
        adjustment.guidance = guidance


def add_guidance_to_claim_adjustments(claim: Claim) -> None:
    """Adds guidance to a claim object in-place"""
    for claim_835 in claim.edi_mappings:
        for service in claim_835.services:
            for adjustment in service.adjustments:
                add_guidance_to_adjustment(adjustment)

    for adjustment in claim.adjustments:
        add_guidance_to_adjustment(adjustment)
