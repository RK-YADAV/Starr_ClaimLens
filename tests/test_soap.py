from __future__ import annotations

import pytest
import httpx

from copilot import database, soap


def test_core_client_uses_sandbox_operation_contract():
    requests = []
    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        action = request.headers.get("SOAPAction", "").strip('"')
        if action.endswith("/Login"):
            body = "<LoginResponse><SessionToken>safe-test-token</SessionToken></LoginResponse>"
        elif action.endswith("/GetPolicy"):
            body = ("<GetPolicyResponse><PolicyNumber>P1</PolicyNumber><Plan>Starr Smart Health</Plan>"
                    "<MemberName>Test Member</MemberName><Age>66</Age><Gender>F</Gender>"
                    "<DateOfBirth>1960-01-02</DateOfBirth><SumInsured>500000</SumInsured>"
                    "<FirstPolicyStartDate>2020-01-01</FirstPolicyStartDate></GetPolicyResponse>")
        else:
            body = "<Response><ReferenceNumber>R1</ReferenceNumber><Status>RECEIVED</Status></Response>"
        return httpx.Response(200, text=f'<Envelope xmlns="http://schemas.xmlsoap.org/soap/envelope/">{body}</Envelope>')

    http = httpx.Client(transport=httpx.MockTransport(respond))
    client = soap.CoreClient(endpoint="https://sandbox.example/core", username="sandbox", password="test", http_client=http)
    policy = client.get_policy("P1")
    assert policy["plan_name"] == "Starr Smart Health"
    assert policy["member_name"] == "Test Member"
    assert policy["member_age"] == "66"
    assert policy["member_gender"] == "F"
    assert policy["member_dob"] == "1960-01-02"
    assert policy["sum_insured"] == "500000"
    assert policy["start_date"] == "2020-01-01"
    assert len(requests) == 2
    request_body = requests[-1].content.decode()
    assert "http://starrhealth.example/core/v1" in request_body
    assert "<core:SessionToken>safe-test-token</core:SessionToken>" in request_body
    assert "<soapenv:Header>" not in request_body
    assert requests[-1].url.path == "/core"
    assert requests[-1].headers["SOAPAction"].strip('"').endswith("/GetPolicy")
    http.close()


def test_service_policy_dates_normalize_without_inventing_values():
    assert soap._service_date("14/10/2020") == "2020-10-14"
    assert soap._service_date("2020-10-14T00:00:00Z") == "2020-10-14"
    assert soap._service_date("not a date") is None


@pytest.fixture
def soap_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "soap-db"))
    monkeypatch.setenv("SOAP_MODE", "mock")
    database.init_db()
    return tmp_path


def test_submit_accepts_and_reuses_idempotent_key(soap_db):
    first = soap.submit("CLM-SOAP-1", "approve", "100.00")
    assert first["status"] == "accepted"
    assert first["simulated"] is True
    assert first["reused"] is False
    assert first["response_code"] == "SIMULATED_ACCEPTED"
    assert first["correlation_id"]

    second = soap.submit("CLM-SOAP-1", "approve", "100.00")
    assert second["reused"] is True
    assert second["idempotency_key"] == first["idempotency_key"]
    assert second["correlation_id"] == first["correlation_id"]

    db = database.connect()
    try:
        count = db.execute(
            "SELECT COUNT(*) FROM soap_submissions WHERE claim_id = ?",
            ("CLM-SOAP-1",),
        ).fetchone()[0]
        assert count == 1
    finally:
        db.close()


def test_submit_rejects_non_mock_mode(soap_db, monkeypatch):
    monkeypatch.setenv("SOAP_MODE", "external")
    with pytest.raises(RuntimeError, match="SOAP_MODE_UNSUPPORTED"):
        soap.submit("CLM-SOAP-2", "approve", "50.00")


def test_retry_exhausted_delivery_reuses_same_key(soap_db, monkeypatch):
    monkeypatch.setenv("SOAP_MODE", "http")
    db = database.connect()
    try:
        now = database.utcnow()
        db.execute(
            "INSERT INTO soap_submissions(idempotency_key,claim_id,decision_version,decision,payable_amount,status,simulated,correlation_id,response_code,attempts,created_at,updated_at) VALUES ('same-key','C1',1,'approve','100.00','failed',0,'corr','RETRY_EXHAUSTED',8,?,?)",
            (now, now),
        )
        db.commit()
    finally:
        db.close()
    retry = soap.submit("C1", "approve", "100.00")
    assert retry["status"] == "pending"
    assert retry["requeued"] is True
    assert retry["idempotency_key"] == "same-key"
    db = database.connect()
    try:
        assert db.execute("SELECT COUNT(*) FROM soap_submissions WHERE claim_id='C1'").fetchone()[0] == 1
    finally:
        db.close()


def test_reconcile_missing_and_matching_submission(soap_db):
    assert soap.reconcile("missing-claim") is None

    soap.submit("CLM-SOAP-3", "approve", "25.50")
    result = soap.reconcile("CLM-SOAP-3")
    assert result is not None
    assert result["claim_id"] == "CLM-SOAP-3"
    assert result["submission_status"] == "accepted"
    assert result["core_status"] == "approve"
    assert result["matches"] is True
    assert result["simulated"] is True
