# test_handler.py
import pytest
from decimal import Decimal

from handler import execute_action, handle_webhook


# --------------------------------------------------------------------------- #
# Helper expected values for the default payload
# --------------------------------------------------------------------------- #
DEFAULT_PAYLOAD = {
    "gross_revenue": 15000.0,
    "royalty_percentage": 6.5,
    "mdr_fee": 0.039,
    "iss_rate": 0.03,
    "irrf_rate": 0.011,
    "unit_count": 12,
}


def test_calculate_net_franchise_payout_default():
    """Validate the primary calculation against a known sample."""
    result = execute_action(
        "calculate_net_franchise_payout", DEFAULT_PAYLOAD, tenant_ctx={}
    )

    # Expected numeric results
    expected_royalty = round(15000.0 * 6.5 / 100, 2)          # 975.00
    expected_mdr = round(15000.0 * 0.039, 2)                 # 585.00
    expected_net_before = round(15000.0 - expected_royalty - expected_mdr, 2)  # 13540.00

    expected_tax_breakdown = {
        "ISS": round(expected_net_before * 0.03, 2),        # 406.20
        "IRRF": round(expected_net_before * 0.011, 2),      # 148.94
        "CSLL": 0.0,
        "PIS": 0.0,
        "COFINS": 0.0,
    }
    expected_total_tax = round(
        sum(expected_tax_breakdown.values()), 2
    )  # 555.14
    expected_net_payout = round(expected_net_before - expected_total_tax, 2)  # 12984.86

    # Assertions on the result structure
    assert result["gross_revenue"] == 15000.0
    assert result["royalty_amount"] == expected_royalty
    assert result["mdr_amount"] == expected_mdr
    assert result["net_before_taxes"] == expected_net_before
    assert result["tax_breakdown"] == expected_tax_breakdown
    assert result["total_tax"] == expected_total_tax
    assert result["net_payout"] == expected_net_payout
    # No async sync data should be present without a token
    assert "asaas_sync" not in result


def test_secondary_actions_edge_cases():
    """Exercise the secondary actions with edge‑case numeric values."""
    # 1. simulate_tax_withholding_impact with zero gross (should yield all zeros)
    zero_payload = {
        "gross_revenue": 0,
        "royalty_percentage": 5,
        "mdr_fee": 0.02,
        "iss_rate": 0.03,
        "irrf_rate": 0.01,
    }
    sim_result = execute_action(
        "simulate_tax_withholding_impact", zero_payload, tenant_ctx={}
    )
    base = sim_result["base"]
    assert base["gross_revenue"] == 0
    assert base["royalty_amount"] == 0.0
    assert base["mdr_amount"] == 0.0
    assert base["net_before_taxes"] == 0.0
    assert all(v == 0.0 for v in base["tax_breakdown"].values())
    assert base["total_tax"] == 0.0
    assert base["net_payout"] == 0.0
    assert sim_result["additional_irrf"] == 0.0
    assert sim_result["net_after_additional"] == 0.0
    assert sim_result["difference"] == 0.0

    # 2. generate_compliance_report with overdue days and Decimal unit count
    comp_payload = {
        "gross_revenue": 2000,
        "unit_count": Decimal("5.5"),
        "overdue_days": 45,
    }
    comp_result = execute_action(
        "generate_compliance_report", comp_payload, tenant_ctx={}
    )
    expected_fine_rate = 0.02 + (0.01 * 45 / 30)  # 0.035
    expected_fine_amount = round(2000 * expected_fine_rate, 2)  # 70.00
    assert comp_result["unit_count"] == float(Decimal("5.5"))
    assert comp_result["overdue_days"] == 45
    assert comp_result["fine_rate"] == expected_fine_rate
    assert comp_result["fine_amount"] == expected_fine_amount
    assert comp_result["status"] == "COMPLIANCE_WARNING"


def test_handle_webhook_payment_failed():
    """Validate webhook handling for a payment‑failed event."""
    webhook_payload = {
        "gross_revenue": 1000,
        "royalty_percentage": 5,
        "mdr_fee": 0.02,
        "iss_rate": 0.03,
        "irrf_rate": 0.01,
        "days_overdue": 10,
    }
    response = handle_webhook(
        "invoice.payment_failed", webhook_payload, tenant_ctx={}
    )
    # Core expectations
    assert response["handled"] is True
    assert response["event_type"] == "invoice.payment_failed"
    # Compliance fields must be present
    assert response["overdue_days"] == 10
    assert "fine_rate" in response
    assert "fine_amount" in response
    assert response["status"] in {"COMPLIANCE_OK", "COMPLIANCE_WARNING"}


def test_error_handling_and_invalid_inputs():
    """Boundary checks: unknown actions, missing fields, non‑numeric values."""
    # Unknown action raises ValueError
    with pytest.raises(ValueError) as exc:
        execute_action("unknown_action", {}, tenant_ctx={})
    assert "Unknown action" in str(exc.value)

    # Missing required field triggers validation error
    incomplete_payload = {
        "gross_revenue": 5000,
        "royalty_percentage": 5,
        # mdr_fee omitted
        "iss_rate": 0.03,
        "irrf_rate": 0.01,
    }
    with pytest.raises(ValueError) as exc:
        execute_action("calculate_net_franchise_payout", incomplete_payload, tenant_ctx={})
    assert "Missing required field(s)" in str(exc.value)

    # Non‑numeric value for a numeric field raises ValueError
    bad_payload = {
        "gross_revenue": "not-a-number",
        "royalty_percentage": 5,
        "mdr_fee": 0.02,
        "iss_rate": 0.03,
        "irrf_rate": 0.01,
    }
    with pytest.raises(ValueError) as exc:
        execute_action("calculate_net_franchise_payout", bad_payload, tenant_ctx={})
    assert "must be numeric" in str(exc.value)