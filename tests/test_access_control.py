"""Phase 2 access-control and tenancy tests (Plan tests 1-11).

Written test-first against PostgreSQL using httpx with cookie auth and CSRF headers.
"""

from __future__ import annotations

from tests.conftest import PracticeClient


def _signup_and_login(
    client: PracticeClient, email: str, password: str = "StrongPass!123", firm_name: str = "Firm"
) -> dict:
    resp = client.signup(email=email, password=password, firm_name=firm_name)
    assert resp.status_code == 201, f"Expected 201 on signup, got {resp.status_code}: {resp.text}"
    login_resp = client.login(email=email, password=password)
    assert login_resp.status_code == 200, (
        f"Expected 200 on login, got {login_resp.status_code}: {login_resp.text}"
    )
    assert "pd_session" in client.raw.cookies, "Expected pd_session HttpOnly cookie after login"
    assert "pd_csrf" in client.raw.cookies, "Expected pd_csrf cookie after login"
    return resp.json()


def _create_workspace(client: PracticeClient, name: str) -> str:
    resp = client.post("/api/workspaces", json={"name": name})
    assert resp.status_code == 201, (
        f"Expected 201 creating workspace, got {resp.status_code}: {resp.text}"
    )
    return resp.json()["workspace_id"]


def _add_firm_member(
    owner: PracticeClient,
    member_client: PracticeClient,
    firm_id: str,
    email: str,
    role: str,
    password: str = "StrongPass!123",
) -> str:
    signup = member_client.signup(email=email, password=password, join_firm_id=firm_id)
    assert signup.status_code == 201, (
        f"Expected 201 on join signup, got {signup.status_code}: {signup.text}"
    )
    membership_id = signup.json()["membership_id"]
    approve = owner.post(f"/api/firm/members/{membership_id}/approve", json={"role": role})
    assert approve.status_code == 200, (
        f"Expected 200 approving member, got {approve.status_code}: {approve.text}"
    )
    login = member_client.login(email=email, password=password)
    assert login.status_code == 200, (
        f"Expected 200 on member login, got {login.status_code}: {login.text}"
    )
    return signup.json()["user_id"]


# Test 1
def test_unauthenticated_returns_401(make_client, sample_pdf_bytes: bytes) -> None:
    anon = make_client()
    fake_wid = "00000000-0000-0000-0000-000000000001"

    r_list = anon.get(f"/api/workspaces/{fake_wid}/documents")
    assert r_list.status_code == 401, f"Expected 401 unauthenticated GET, got {r_list.status_code}"

    r_upload = anon.post(
        f"/api/workspaces/{fake_wid}/documents",
        files={"file": ("invoice.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert r_upload.status_code == 401, (
        f"Expected 401 unauthenticated POST, got {r_upload.status_code}"
    )


# Test 2
def test_cross_firm_access_returns_404(make_client, sample_pdf_bytes: bytes) -> None:
    firm_a = make_client()
    firm_b = make_client()
    _signup_and_login(firm_a, "owner_a@firma.test", firm_name="Firm A")
    _signup_and_login(firm_b, "owner_b@firmb.test", firm_name="Firm B")

    ws_a = _create_workspace(firm_a, "Juniper Transit")
    up = firm_a.post(
        f"/api/workspaces/{ws_a}/documents",
        files={"file": ("steel.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202, f"Expected 202 upload, got {up.status_code}"
    doc_id = up.json()["document_id"]

    assert firm_b.get(f"/api/workspaces/{ws_a}/documents").status_code == 404
    assert firm_b.get(f"/api/workspaces/{ws_a}/documents/{doc_id}").status_code == 404
    assert (
        firm_b.post(
            f"/api/workspaces/{ws_a}/documents",
            files={"file": ("x.pdf", sample_pdf_bytes, "application/pdf")},
        ).status_code
        == 404
    )


# Test 3
def test_unassigned_same_firm_accountant_returns_404(make_client) -> None:
    owner = make_client()
    acct = make_client()
    firm = _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")
    ws_id = _create_workspace(owner, "Meridian Venue Works")
    _add_firm_member(owner, acct, firm["firm_id"], "unassigned@firm.test", role="accountant")

    assert acct.get(f"/api/workspaces/{ws_id}/documents").status_code == 404


# Test 4
def test_assigned_accountant_allowed(make_client, sample_pdf_bytes: bytes) -> None:
    owner = make_client()
    acct = make_client()
    firm = _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")
    ws_id = _create_workspace(owner, "Juniper Transit")
    acct_uid = _add_firm_member(owner, acct, firm["firm_id"], "acct@firm.test", role="accountant")

    assign = owner.post(f"/api/workspaces/{ws_id}/assignments", json={"user_id": acct_uid})
    assert assign.status_code == 200, f"Expected 200 on assignment, got {assign.status_code}"

    up = acct.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("steel.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = up.json()["document_id"]
    assert acct.get(f"/api/workspaces/{ws_id}/documents").status_code == 200
    assert acct.get(f"/api/workspaces/{ws_id}/documents/{doc_id}").status_code == 200


# Test 5
def test_accountant_owner_only_action_returns_403(make_client) -> None:
    owner = make_client()
    acct = make_client()
    other = make_client()
    firm = _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")
    ws_id = _create_workspace(owner, "Juniper Transit")
    acct_uid = _add_firm_member(owner, acct, firm["firm_id"], "acct@firm.test", role="accountant")
    other_uid = _add_firm_member(
        owner, other, firm["firm_id"], "acct2@firm.test", role="accountant"
    )
    owner.post(f"/api/workspaces/{ws_id}/assignments", json={"user_id": acct_uid})

    # Assigned accountant tries owner/admin-only actions on their assigned workspace / firm
    assert acct.post("/api/workspaces", json={"name": "Unauthorized WS"}).status_code == 403
    assert (
        acct.post(f"/api/workspaces/{ws_id}/assignments", json={"user_id": other_uid}).status_code
        == 403
    )


# Test 6
def test_client_user_confined_to_own_workspace_and_denied_retry_export_403(
    make_client, sample_pdf_bytes: bytes
) -> None:
    owner = make_client()
    client_u = make_client()
    firm = _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")
    ws1 = _create_workspace(owner, "Client One")
    ws2 = _create_workspace(owner, "Client Two")
    cu_uid = _add_firm_member(
        owner, client_u, firm["firm_id"], "cu@client1.test", role="client_user"
    )
    owner.post(f"/api/workspaces/{ws1}/assignments", json={"user_id": cu_uid})

    # Allowed inside own workspace
    up = client_u.post(
        f"/api/workspaces/{ws1}/documents",
        files={"file": ("doc.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = up.json()["document_id"]
    job_id = up.json()["job_id"]

    # Denied 404 on unassigned workspace
    assert client_u.get(f"/api/workspaces/{ws2}/documents").status_code == 404

    # Denied 403 on export and manual retry inside own workspace
    assert client_u.get(f"/api/workspaces/{ws1}/documents/{doc_id}/export").status_code == 403
    assert client_u.post(f"/api/workspaces/{ws1}/jobs/{job_id}/retry").status_code == 403


# Test 7
def test_signup_does_not_grant_existing_firm_access(make_client) -> None:
    owner = make_client()
    stranger = make_client()
    firm = _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")
    ws_id = _create_workspace(owner, "Private Client")

    # Join request remains pending_approval until owner approves
    join_resp = stranger.signup(
        email="stranger@firm.test",
        password="StrongPass!123",
        join_firm_id=firm["firm_id"],
    )
    assert join_resp.status_code == 201
    assert join_resp.json()["membership_status"] == "pending_approval"

    login_resp = stranger.login("stranger@firm.test", "StrongPass!123")
    assert login_resp.status_code in (401, 403)
    assert stranger.get(f"/api/workspaces/{ws_id}/documents").status_code in (401, 403, 404)


# Test 8
def test_csrf_missing_or_bad_origin_rejected_403(make_client) -> None:
    owner = make_client()
    _signup_and_login(owner, "owner@firm.test", firm_name="Alpha Practice")

    # Missing X-CSRF-Token header
    r_no_csrf = owner.post("/api/workspaces", json={"name": "WS1"}, include_csrf=False)
    assert r_no_csrf.status_code == 403, f"Expected 403 missing CSRF, got {r_no_csrf.status_code}"

    # Bad Origin header
    r_bad_origin = owner.raw.post(
        "/api/workspaces",
        json={"name": "WS2"},
        headers={
            "Origin": "https://evil.example",
            "X-CSRF-Token": owner.raw.cookies.get("pd_csrf", ""),
        },
    )
    assert r_bad_origin.status_code == 403, (
        f"Expected 403 bad Origin, got {r_bad_origin.status_code}"
    )


# Test 9
def test_citation_link_reauthorized_every_request(make_client, sample_pdf_bytes: bytes) -> None:
    owner = make_client()
    acct = make_client()
    other_firm = make_client()
    firm_a = _signup_and_login(owner, "owner@firma.test", firm_name="Firm A")
    _signup_and_login(other_firm, "owner@firmb.test", firm_name="Firm B")
    ws_id = _create_workspace(owner, "Juniper Transit")
    acct_uid = _add_firm_member(
        owner, acct, firm_a["firm_id"], "acct@firma.test", role="accountant"
    )
    owner.post(f"/api/workspaces/{ws_id}/assignments", json={"user_id": acct_uid})

    up = owner.post(
        f"/api/workspaces/{ws_id}/documents",
        files={"file": ("doc.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = up.json()["document_id"]
    citation_url = f"/api/workspaces/{ws_id}/documents/{doc_id}/pages/1"

    # Cross-firm denied 404
    assert other_firm.get(citation_url).status_code == 404

    # Revoke accountant's assignment and re-check the previously accessible citation URL
    rev = owner.delete(f"/api/workspaces/{ws_id}/assignments/{acct_uid}")
    assert rev.status_code in (200, 204)
    assert acct.get(citation_url).status_code == 404


# Test 10
def test_export_scoped_to_workspace(make_client, sample_pdf_bytes: bytes) -> None:
    owner = make_client()
    other_firm = make_client()
    _signup_and_login(owner, "owner@firma.test", firm_name="Firm A")
    _signup_and_login(other_firm, "owner@firmb.test", firm_name="Firm B")
    ws1 = _create_workspace(owner, "Juniper")
    ws2 = _create_workspace(owner, "Meridian")

    up = owner.post(
        f"/api/workspaces/{ws1}/documents",
        files={"file": ("doc.pdf", sample_pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 202
    doc_id = up.json()["document_id"]

    assert owner.get(f"/api/workspaces/{ws1}/documents/{doc_id}/export").status_code == 200
    assert owner.get(f"/api/workspaces/{ws2}/documents/{doc_id}/export").status_code == 404
    assert other_firm.get(f"/api/workspaces/{ws1}/documents/{doc_id}/export").status_code == 404


# Test 11
def test_dedup_non_disclosure_across_firms_and_workspaces(
    make_client, sample_pdf_bytes: bytes
) -> None:
    firm_a = make_client()
    firm_b = make_client()
    _signup_and_login(firm_a, "owner@firma.test", firm_name="Firm A")
    _signup_and_login(firm_b, "owner@firmb.test", firm_name="Firm B")

    ws_a1 = _create_workspace(firm_a, "WS A1")
    ws_a2 = _create_workspace(firm_a, "WS A2")
    ws_b1 = _create_workspace(firm_b, "WS B1")

    r1 = firm_a.post(
        f"/api/workspaces/{ws_a1}/documents",
        files={"file": ("inv.pdf", sample_pdf_bytes, "application/pdf")},
    )
    r2 = firm_a.post(
        f"/api/workspaces/{ws_a2}/documents",
        files={"file": ("inv.pdf", sample_pdf_bytes, "application/pdf")},
    )
    r3 = firm_b.post(
        f"/api/workspaces/{ws_b1}/documents",
        files={"file": ("inv.pdf", sample_pdf_bytes, "application/pdf")},
    )
    for r in (r1, r2, r3):
        assert r.status_code == 202, f"Expected 202, got {r.status_code}"
        assert r.json()["deduplicated"] is False

    ids = {r1.json()["document_id"], r2.json()["document_id"], r3.json()["document_id"]}
    assert len(ids) == 3
