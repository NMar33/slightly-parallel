"""The operator's effective-dated local prices, exercised through the Usage endpoints."""
import pytest

URL = "/api/usage/subscriptions"
TERMS = {"tool": "codex", "account": "local-a", "plan": "Personal", "amount": "20.50", "currency": "AUD",
         "period": "month", "effective_from": "2026-12-01"}


def test_subscription_terms_keep_history_and_refuse_stale_edits(client):
    assert client.get(URL).json() == {"prices": []}
    def save(terms, previous=None):
        return client.post(URL, json={"terms": terms, "previous": previous})

    original = save(TERMS).json()["prices"][0]
    assert original["amount"] == "20.5"
    assert save(TERMS).json()["prices"] == [original]
    changed = {**TERMS, "amount": "25"}
    assert save(changed).status_code == 409
    assert save(changed, original).json()["prices"] == [changed]
    assert save({**TERMS, "currency": "USD"}, original).status_code == 409
    future = {**TERMS, "effective_from": "2027-01-01", "amount": "30"}
    assert save(future).json()["prices"] == [changed, future]
    other = {**future, "account": "local-b", "amount": "0"}
    assert save(other).json()["prices"] == [changed, future, other]
    assert client.get(URL).json()["prices"] == [changed, future, other]


@pytest.mark.parametrize("field,value", [("amount", "-1"), ("amount", "nan"), ("amount", 1.234),
                                         ("effective_from", "2026-02-30"), ("currency", "12A"), ("account", " ")])
def test_invalid_terms_and_agent_writes_leave_no_price(client, field, value):
    assert client.post(URL, json={"terms": {**TERMS, field: value}}).status_code == 422
    assert client.post(URL, json={"terms": TERMS, "agent_id": "cc-other"}).status_code == 422
    assert client.get(URL).json() == {"prices": []}


def test_broken_subscription_file_is_preserved(client, data_root):
    path = data_root / ".usage" / "subscription-prices.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"broken")
    assert client.get(URL).status_code == 409
    assert client.post(URL, json={"terms": TERMS}).status_code == 409
    assert path.read_bytes() == b"broken"
