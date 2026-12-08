"""Memory behaviour: persistence, scoping and isolation."""

from __future__ import annotations


def test_remember_and_recall_user_scope(runtime):
    runtime.remember("cust_001", "contact_preference", "email", category="preference")

    facts = runtime.recall("cust_001", all_scopes=True)
    match = [fact for fact in facts if fact.key == "contact_preference"]
    assert match and match[0].value == "email"
    assert match[0].case_id is None


def test_memory_query_is_answered_without_worker(runtime):
    runtime.remember("cust_001", "contact_preference", "email")
    view = runtime.run_task(user_id="cust_001", message="Which support channel do I prefer?")

    assert view.status.value == "completed"
    assert view.route == "respond"
    assert "email" in view.final_response


def test_case_memory_is_isolated_between_cases(runtime):
    runtime.remember(
        "cust_003", "technical_issue", "EVAL-SECRET-CASE-A", case_id="EVAL-CASE-A"
    )

    other_case = runtime.run_task(
        user_id="cust_003",
        message="My login issue is back. What did we try last time?",
        case_id="EVAL-CASE-B",
    )

    assert "EVAL-SECRET-CASE-A" not in other_case.final_response
    assert "Using saved case context" not in other_case.final_response


def test_case_memory_is_visible_in_the_same_case(runtime):
    runtime.remember(
        "cust_003", "technical_issue", "login loop after v4.2", case_id="CASE-1"
    )
    view = runtime.run_task(
        user_id="cust_003",
        message="My login issue is back. What did we try last time?",
        case_id="CASE-1",
    )

    assert view.status.value == "completed"
    assert "Using saved case context" in view.final_response
    assert "login loop after v4.2" in view.final_response


def test_memory_does_not_leak_between_users(runtime):
    runtime.remember("cust_001", "contact_preference", "email")

    other_user = runtime.run_task(user_id="cust_002", message="Which support channel do I prefer?")

    assert "you prefer" not in other_user.final_response.lower()
    assert "contact_preference" not in other_user.final_response.lower()


def test_update_and_delete_memory(runtime):
    runtime.remember("cust_001", "contact_preference", "email")
    updated = runtime.update_memory("cust_001", "contact_preference", "sms")
    assert updated is not None and updated.value == "sms"

    deleted = runtime.clear_memory("cust_001")
    assert deleted >= 1
    assert runtime.recall("cust_001", all_scopes=True) == []


def test_delete_case_memory_keeps_user_memory(runtime):
    runtime.remember("cust_001", "contact_preference", "email")
    runtime.remember("cust_001", "technical_issue", "login loop", case_id="CASE-1")

    deleted = runtime.clear_memory("cust_001", "CASE-1")

    assert deleted == 1
    remaining = runtime.recall("cust_001", all_scopes=True)
    assert [fact.key for fact in remaining] == ["contact_preference"]
