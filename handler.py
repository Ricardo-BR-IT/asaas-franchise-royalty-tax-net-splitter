# handler.py
import json
import math
import hashlib
import hmac
import re
import datetime
import decimal
import statistics
import urllib.parse
from typing import Any, Dict, Tuple, Optional

try:
    import httpx  # optional live API sync
except ImportError:
    httpx = None  # type: ignore


# --------------------------------------------------------------------------- #
#  Helpers
# --------------------------------------------------------------------------- #
def _validate_numeric(field: str, value: Any) -> float:
    """Validate that *value* is numeric and return it as float."""
    if isinstance(value, (int, float, decimal.Decimal)):
        return float(value)
    raise ValueError(f"Field '{field}' must be numeric, got {type(value).__name__}")


def _require_fields(payload: Dict[str, Any], fields: Tuple[str, ...]) -> None:
    """Raise ValueError if any of *fields* is missing or None."""
    missing = [f for f in fields if payload.get(f) is None]
    if missing:
        raise ValueError(f"Missing required field(s): {', '.join(missing)}")


def _mod11(number: str) -> int:
    """Calculate Mod‑11 checksum for CPF/CNPJ."""
    number = re.sub(r"\D", "", number)
    weights = list(range(len(number) + 1, 1, -1))
    total = sum(int(d) * w for d, w in zip(number, weights))
    return (total * 10) % 11


def _crc16_ccitt(data: bytes) -> int:
    """CRC‑16‑CCITT (XModem) checksum."""
    crc = 0x0000
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if (crc & 0x8000) else crc << 1
            crc &= 0xFFFF
    return crc


def _hmac_sha256(secret: str, message: str) -> str:
    """Return hex HMAC‑SHA256."""
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def _sync_asaas(endpoint: str, tenant_ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Optional sync with Asaas API if access_token is present."""
    token = tenant_ctx.get("access_token")
    if not token or not httpx:
        return None
    url = f"https://api.asaas.com/v3{endpoint}"
    headers = {"Authorization": f"Bearer {token}"}
    try:
        resp = httpx.get(url, headers=headers, timeout=5.0)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


# --------------------------------------------------------------------------- #
#  Domain calculations
# --------------------------------------------------------------------------- #
def _calculate_taxes(net: float, rates: Dict[str, float]) -> Tuple[Dict[str, float], float]:
    """Return a breakdown of taxes and the total tax amount."""
    tax_breakdown: Dict[str, float] = {}
    total_tax = 0.0
    for name, rate in rates.items():
        amount = round(net * rate, 2)
        tax_breakdown[name] = amount
        total_tax += amount
    return tax_breakdown, round(total_tax, 2)


def _calculate_net_franchise_payout(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Core payout calculation respecting Brazilian fiscal rules."""
    _require_fields(
        payload,
        ("gross_revenue", "royalty_percentage", "mdr_fee", "iss_rate", "irrf_rate"),
    )

    gross = _validate_numeric("gross_revenue", payload.get("gross_revenue"))
    royalty_pct = _validate_numeric("royalty_percentage", payload.get("royalty_percentage"))
    mdr_fee = _validate_numeric("mdr_fee", payload.get("mdr_fee"))
    iss_rate = _validate_numeric("iss_rate", payload.get("iss_rate"))
    irrf_rate = _validate_numeric("irrf_rate", payload.get("irrf_rate"))
    csll_rate = _validate_numeric("csll_rate", payload.get("csll_rate", 0))
    pis_rate = _validate_numeric("pis_rate", payload.get("pis_rate", 0))
    cofins_rate = _validate_numeric("cofins_rate", payload.get("cofins_rate", 0))

    if gross <= 0:
        return {
            "gross_revenue": gross,
            "royalty_amount": 0.0,
            "mdr_amount": 0.0,
            "net_before_taxes": 0.0,
            "tax_breakdown": {k: 0.0 for k in ("ISS", "IRRF", "CSLL", "PIS", "COFINS")},
            "total_tax": 0.0,
            "net_payout": 0.0,
        }

    royalty = round(gross * royalty_pct / 100, 2)
    mdr = round(gross * mdr_fee, 2)
    net_before = round(gross - royalty - mdr, 2)

    tax_rates = {
        "ISS": iss_rate,
        "IRRF": irrf_rate,
        "CSLL": csll_rate,
        "PIS": pis_rate,
        "COFINS": cofins_rate,
    }
    tax_breakdown, total_tax = _calculate_taxes(net_before, tax_rates)
    net_payout = round(net_before - total_tax, 2)

    return {
        "gross_revenue": gross,
        "royalty_amount": royalty,
        "mdr_amount": mdr,
        "net_before_taxes": net_before,
        "tax_breakdown": tax_breakdown,
        "total_tax": total_tax,
        "net_payout": net_payout,
    }


def _simulate_tax_withholding_impact(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Simulate an extra 2% IRRF withholding on the net before taxes."""
    base = _calculate_net_franchise_payout(payload)
    additional_irrf = round(base["net_before_taxes"] * 0.02, 2)
    net_after = round(base["net_before_taxes"] - base["total_tax"] - additional_irrf, 2)
    return {
        "base": base,
        "additional_irrf": additional_irrf,
        "net_after_additional": net_after,
        "difference": round(net_after - base["net_payout"], 2),
    }


def _generate_compliance_report(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Generate a compliance report with overdue-payment fine calculations."""
    overdue_days = int(payload.get("overdue_days", 0))
    unit_count = _validate_numeric("unit_count", payload.get("unit_count", 0))
    gross = _validate_numeric("gross_revenue", payload.get("gross_revenue", 0))

    # Fine: 2% + 1% per month (pro-rated by days)
    fine_rate = 0.02 + (0.01 * overdue_days / 30)
    fine_amount = round(gross * fine_rate, 2)

    return {
        "unit_count": unit_count,
        "overdue_days": overdue_days,
        "fine_rate": fine_rate,
        "fine_amount": fine_amount,
        "status": "COMPLIANCE_OK" if overdue_days == 0 else "COMPLIANCE_WARNING",
    }


# --------------------------------------------------------------------------- #
#  Public API
# --------------------------------------------------------------------------- #
def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Dispatch *action* to the appropriate domain routine."""
    if action == "calculate_net_franchise_payout":
        result = _calculate_net_franchise_payout(payload)
    elif action == "simulate_tax_withholding_impact":
        result = _simulate_tax_withholding_impact(payload)
    elif action == "generate_compliance_report":
        result = _generate_compliance_report(payload)
    else:
        raise ValueError(f"Unknown action '{action}'")

    sync_data = _sync_asaas("/clients", tenant_ctx)
    if sync_data:
        result["asaas_sync"] = sync_data

    return result


def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    """Classify Asaas webhook events and produce a deterministic response."""
    output: Dict[str, Any] = {"handled": False, "event_type": event_type}

    if event_type in {"invoice.payment_failed", "PAYMENT_OVERDUE"}:
        payload.setdefault("overdue_days", payload.get("days_overdue", 0))
        output.update(_generate_compliance_report(payload))
        output["handled"] = True
    elif event_type in {"orders/paid", "order.created"}:
        output.update(_calculate_net_franchise_payout(payload))
        output["handled"] = True
    elif event_type == "invoice.payment_succeeded":
        output["status"] = "PAYMENT_SUCCESS"
        output["handled"] = True

    return output