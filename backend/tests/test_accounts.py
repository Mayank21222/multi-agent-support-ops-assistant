"""Account sign-up, sign-in and per-account isolation.

The demo still works without an account; these tests pin down what an account
adds: a hashed password, a signed session, and a customer profile that no other
account (or guest header) can reach.
"""

from __future__ import annotations

import json

from app.accounts import SessionSigner, hash_password, verify_password

TECHNICAL = "The mobile app crashes every time I open the sync screen. iPhone 15."


def _signup(client, **overrides):
    body = {
        "email": "ada@example.test",
        "password": "correct-horse-1",
        "display_name": "Ada",
        "customer_id": "cust_001",
    }
    body.update(overrides)
    return client.post("/auth/signup", json=body)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_password_is_salted_and_never_recoverable():
    digest = hash_password("correct-horse-1")
    assert "correct-horse-1" not in digest
    assert digest != hash_password("correct-horse-1")
    assert verify_password("correct-horse-1", digest)
    assert not verify_password("correct-horse-2", digest)
    # A corrupt stored value fails closed instead of raising.
    assert not verify_password("correct-horse-1", "not-a-digest")


def test_session_tokens_expire_and_reject_tampering():
    signer = SessionSigner("test-secret", ttl_seconds=60)
    token, expires = signer.issue(user_id="acct_1", role="admin", now=1000)
    claim = signer.verify(token, now=1000)
    assert claim is not None and claim["sub"] == "acct_1"
    assert signer.verify(token, now=expires + 1) is None

    body, _, signature = token.rpartition(".")
    edited = body[:-1] + ("A" if body[-1] != "A" else "B")
    assert signer.verify(f"{edited}.{signature}", now=1000) is None
    assert signer.verify(f"{body}.{'0' * 64}", now=1000) is None


def test_signup_returns_a_session_and_links_one_customer(client):
    response = _signup(client)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["account"]["customer_id"] == "cust_001"
    assert payload["account"]["email"] == "ada@example.test"
    # The hash is never serialised back to the browser.
    assert "password" not in json.dumps(payload).lower()

    me = client.get("/auth/me", headers=_auth(payload["token"]))
    assert me.status_code == 200
    assert me.json()["user_id"] == payload["account"]["user_id"]

    health = client.get("/health").json()
    assert health["accounts"] == 1
    assert health["auth_mode"] == "accounts"


def test_signed_in_account_cannot_act_as_another_customer(client):
    token = _signup(client).json()["token"]

    mine = client.post(
        "/tasks", json={"user_id": "cust_001", "message": TECHNICAL}, headers=_auth(token)
    )
    assert mine.status_code == 200, mine.text

    other = client.post(
        "/tasks", json={"user_id": "cust_002", "message": TECHNICAL}, headers=_auth(token)
    )
    assert other.status_code == 403

    # A request made by someone else is not readable through this account.
    guest = client.post("/tasks", json={"user_id": "cust_002", "message": TECHNICAL})
    assert guest.status_code == 200
    hidden = client.get(f"/tasks/{guest.json()['task_id']}", headers=_auth(token))
    assert hidden.status_code == 404

    # And the signed-in identity wins over a supplied identity header.
    listed = client.get("/tasks?user_id=cust_002", headers=_auth(token))
    assert listed.status_code == 200
    assert {row["user_id"] for row in listed.json()} == {"cust_001"}


def test_guest_mode_still_works_without_an_account(client):
    assert client.get("/health").json()["auth_mode"] == "demo"
    created = client.post("/tasks", json={"user_id": "cust_003", "message": TECHNICAL})
    assert created.status_code == 200
    stacked = client.get("/tasks?user_id=cust_003")
    assert stacked.status_code == 200 and len(stacked.json()) == 1


def test_sign_in_requires_the_right_password(client):
    _signup(client, email="rohan@example.test")

    wrong = client.post(
        "/auth/login", json={"email": "rohan@example.test", "password": "wrong-password"}
    )
    unknown = client.post(
        "/auth/login", json={"email": "nobody@example.test", "password": "wrong-password"}
    )
    assert wrong.status_code == 401 and unknown.status_code == 401
    # Same message either way, so the endpoint cannot enumerate accounts.
    assert wrong.json()["detail"] == unknown.json()["detail"]

    ok = client.post(
        "/auth/login", json={"email": "ROHAN@example.test", "password": "correct-horse-1"}
    )
    assert ok.status_code == 200, ok.text
    assert client.get("/auth/me", headers=_auth(ok.json()["token"])).status_code == 200


def test_duplicate_email_and_claimed_profile_are_refused(client):
    assert _signup(client).status_code == 200

    same_email = _signup(client, customer_id="cust_002")
    assert same_email.status_code == 409
    same_profile = _signup(client, email="second@example.test")
    assert same_profile.status_code == 409


def test_profiles_report_what_is_still_available(client):
    before = client.get("/auth/profiles").json()
    assert [item["customer_id"] for item in before] == [
        "cust_001",
        "cust_002",
        "cust_003",
        "cust_004",
    ]
    assert all(item["available"] for item in before)

    _signup(client)
    after = {item["customer_id"]: item["available"] for item in client.get("/auth/profiles").json()}
    assert after["cust_001"] is False and after["cust_002"] is True


def test_unknown_profile_and_short_password_are_rejected(client):
    assert _signup(client, customer_id="cust_999").status_code == 404
    assert _signup(client, password="short").status_code == 422


def test_forged_or_missing_session_is_rejected(client):
    forged = client.get("/tasks", headers=_auth("not-a-real-token"))
    assert forged.status_code == 401
    assert "sign in again" in forged.json()["detail"].lower()
    assert client.get("/auth/me").status_code == 401
