from decimal import Decimal
from unittest.mock import patch

import pandas as pd
from fastapi.testclient import TestClient

import main
from app.models import EmploymentStatus, ScoreRequest, StatementPayload, StatementType
from data_stuff.feature_calculation import calculate_customer_features
from operations.advice_engine import SIGNAL_CATALOGUE
from operations.build_features import _build_feature_set
from operations.rule_based_scoring import _band, score_from_features


def _base_features(**overrides) -> dict:
    features = {
        "is_verified": True,
        "employment_status": "EMPLOYED",
        "declared_income": 50000.0,
        "observed_monthly_inflow": 50000.0,
        "income_verification_ratio": 1.0,
        "inflow_regularity_cv": 0.15,
        "salary_detected": True,
        "spend_to_income_ratio": 0.6,
        "utility_consistency": 0.9,
        "utility_payment_ratio": 0.08,
        "fuliza_per_month": 0.0,
        "fuliza_escalating": False,
        "mmf_net_flow": 5000.0,
        "mmf_deposit_count": 3,
        "statement_months": 6.0,
        "statement_has_gap": False,
        "other_txn_ratio": 0.02,
        "has_bank": True,
        "has_sacco": True,
    }
    features.update(overrides)
    return features


def test_score_strong_profile_clamps_to_good_band_with_no_gaps():
    score, band, improvement = score_from_features(_base_features())
    assert 700 <= score <= 1000
    assert band == "GOOD"
    assert set(improvement["pillars"]) == {
        "INCOME",
        "SPENDING",
        "REPAYMENT",
        "SAVINGS",
        "DATA_QUALITY",
    }
    assert improvement["top_actions"] == []
    assert len(improvement["strengths_summary"]) == 3
    assert improvement["score_potential"] == 0


def test_score_high_risk_profile_is_poor_with_prioritized_actions():
    risky = _base_features(
        is_verified=False,
        employment_status="UNEMPLOYED",
        declared_income=100000.0,
        observed_monthly_inflow=15000.0,
        income_verification_ratio=0.15,
        inflow_regularity_cv=0.9,
        salary_detected=False,
        spend_to_income_ratio=1.25,
        utility_consistency=0.1,
        utility_payment_ratio=0.01,
        fuliza_per_month=5.0,
        fuliza_escalating=True,
        mmf_net_flow=0.0,
        mmf_deposit_count=0,
        statement_months=1.5,
        statement_has_gap=True,
        other_txn_ratio=0.25,
        has_bank=False,
        has_sacco=False,
    )
    score, band, improvement = score_from_features(risky)
    assert score == 300
    assert band == "POOR"
    assert improvement["score_potential"] > 0
    assert len(improvement["top_actions"]) == 3
    priorities = [item["priority"] for item in improvement["top_actions"]]
    assert priorities == sorted(priorities)
    assert all(p == 1 for p in priorities)


def test_band_thresholds():
    assert _band(700) == "GOOD"
    assert _band(699) == "FAIR"
    assert _band(550) == "FAIR"
    assert _band(549) == "POOR"


def test_all_emitted_signal_keys_exist_in_advice_catalogue():
    captured_keys = set()

    import operations.rule_based_scoring as rbs

    original = rbs.build_improvement_report

    def spy(breakdown, features):
        captured_keys.update(breakdown.keys())
        return original(breakdown, features)

    with patch.object(rbs, "build_improvement_report", side_effect=spy):
        score_from_features(_base_features())
        score_from_features(
            _base_features(
                is_verified=False,
                employment_status="STUDENT",
                income_verification_ratio=0.2,
                inflow_regularity_cv=0.5,
                spend_to_income_ratio=0.95,
                utility_consistency=0.6,
                fuliza_per_month=2.0,
                fuliza_escalating=True,
                mmf_net_flow=0.0,
                mmf_deposit_count=1,
                statement_months=4.0,
                statement_has_gap=True,
                other_txn_ratio=0.2,
            )
        )
        score_from_features(
            _base_features(
                employment_status="RETIRED",
                income_verification_ratio=3.0,
                spend_to_income_ratio=1.2,
                utility_consistency=0.2,
                fuliza_per_month=5.0,
            )
        )

    assert captured_keys
    assert captured_keys <= set(SIGNAL_CATALOGUE.keys())


def test_build_feature_set_computes_verification_ratio_and_empty_defaults():
    req = ScoreRequest(
        id="u-1",
        natId="12345678",
        isVerified=True,
        employmentStatus=EmploymentStatus.EMPLOYED,
        monthlyIncomeKes=Decimal("40000"),
        statements=[
            StatementPayload(
                statementType=StatementType.MPESA,
                statementUrl="https://example.com/mpesa.pdf",
            )
        ],
    )
    merged = _build_feature_set(
        req,
        {
            "statements_ok": 1,
            "statements_failed": 0,
            "mpesa_features": {"monthly_inflow_avg": 50000.0},
            "bank_features": None,
            "sacco_features": None,
        },
    )
    assert merged["income_verification_ratio"] == 1.25
    assert merged["has_mpesa"] is True
    assert merged["has_bank"] is False

    empty_merged = _build_feature_set(
        req,
        {
            "statements_ok": 0,
            "statements_failed": 1,
            "mpesa_features": None,
            "bank_features": None,
            "sacco_features": None,
        },
    )
    assert empty_merged["income_verification_ratio"] == 0.0
    assert empty_merged["has_mpesa"] is False


def test_calculate_customer_features_empty_dataframe():
    features = calculate_customer_features(pd.DataFrame(), customer_id="cust-0")
    assert features["customer_id"] == "cust-0"
    assert features["total_transactions"] == 0
    assert features["avg_balance"] is None


def test_calculate_customer_features_mpesa_signals_and_no_mutation():
    df = pd.DataFrame(
        [
            {
                "completion_time": pd.Timestamp("2026-01-05 09:00:00"),
                "details": "Salary credit from Acme",
                "paid_in": 60000.0,
                "withdrawn": 0.0,
                "balance": 60000.0,
                "txn_type": "SALARY_OR_BANK_CREDIT",
            },
            {
                "completion_time": pd.Timestamp("2026-01-06 10:00:00"),
                "details": "Paybill KPLC prepaid",
                "paid_in": 0.0,
                "withdrawn": 4000.0,
                "balance": 56000.0,
                "txn_type": "UTILITY_KPLC",
            },
            {
                "completion_time": pd.Timestamp("2026-01-07 11:00:00"),
                "details": "Fuliza repayment",
                "paid_in": 0.0,
                "withdrawn": 1000.0,
                "balance": 55000.0,
                "txn_type": "FULIZA_REPAYMENT",
            },
            {
                "completion_time": pd.Timestamp("2026-01-08 12:00:00"),
                "details": "MMF deposit",
                "paid_in": 0.0,
                "withdrawn": 5000.0,
                "balance": 50000.0,
                "txn_type": "MMF_DEPOSIT",
            },
            {
                "completion_time": pd.Timestamp("2026-01-09 13:00:00"),
                "details": "Sent to 07******479",
                "paid_in": 0.0,
                "withdrawn": 2000.0,
                "balance": 48000.0,
                "txn_type": "P2P_SENT",
            },
            {
                "completion_time": pd.Timestamp("2026-01-09 14:00:00"),
                "details": "Received from 07******479",
                "paid_in": 1000.0,
                "withdrawn": 0.0,
                "balance": 49000.0,
                "txn_type": "P2P_RECEIVED",
            },
            {
                "completion_time": pd.Timestamp("2026-01-09 15:00:00"),
                "details": "Reversal",
                "paid_in": 500.0,
                "withdrawn": 0.0,
                "balance": 49500.0,
                "txn_type": "REVERSAL",
            },
            {
                "completion_time": pd.Timestamp("2026-01-09 16:00:00"),
                "details": "Transaction fee",
                "paid_in": 0.0,
                "withdrawn": 33.0,
                "balance": 49467.0,
                "txn_type": "TRANSACTION_FEE",
            },
        ]
    )
    original_columns = list(df.columns)
    features = calculate_customer_features(df, customer_id="cust-1")

    assert list(df.columns) == original_columns
    assert features["total_transactions"] == 6
    assert features["salary_detected"] is True
    assert features["utility_payment_count"] == 1
    assert features["fuliza_usage_count"] == 1
    assert features["mmf_net_flow"] == 5000.0
    assert features["p2p_network_size"] == 1
    assert features["total_inflow"] == 61000.0
    assert features["total_outflow"] == 12000.0

    df_gap = df.copy()
    df_gap["statement_has_gap"] = True
    gap_features = calculate_customer_features(df_gap)
    assert gap_features["statement_has_gap"] is True
    assert gap_features["avg_balance"] is None
    assert gap_features["min_balance"] is None


def test_api_health_auth_validation_and_score(monkeypatch):
    monkeypatch.setattr(main, "API_KEY", "unit-test-key")
    client = TestClient(main.app)

    assert client.get("/health").json() == {"status": "ok"}

    payload = {
        "id": "u-1",
        "natId": "12345678",
        "isVerified": True,
        "employmentStatus": "EMPLOYED",
        "monthlyIncomeKes": "50000",
        "statements": [],
    }
    assert client.post("/score", json=payload).status_code == 401
    assert (
        client.post(
            "/score", json=payload, headers={"X-API-KEY": "unit-test-key"}
        ).status_code
        == 400
    )

    payload["statements"] = [
        {"statementType": "MPESA", "statementUrl": "https://example.com/s.pdf"}
    ]
    fake_features = {
        "statements_ok": 1,
        "statements_failed": 0,
        "mpesa_features": {
            "monthly_inflow_avg": 50000.0,
            "inflow_regularity_cv": 0.2,
            "salary_detected": True,
            "spend_to_income_ratio": 0.65,
            "utility_consistency": 0.9,
            "utility_payment_ratio": 0.08,
            "fuliza_per_month": 0.0,
            "fuliza_escalating": False,
            "mmf_net_flow": 4000.0,
            "mmf_deposit_count": 2,
            "statement_months": 6.0,
            "statement_has_gap": False,
            "other_txn_ratio": 0.01,
        },
        "bank_features": None,
        "sacco_features": None,
    }
    with patch("app.scorer._fetch_statement_features", return_value=fake_features):
        resp = client.post(
            "/score", json=payload, headers={"X-API-KEY": "unit-test-key"}
        )

    assert resp.status_code == 200
    data = resp.json()
    assert 700 <= data["creditScore"] <= 1000
    assert data["creditScoreBand"] == "GOOD"
    assert "pillars" in data["improvement"]
    assert "scorePotential" in data["improvement"]
