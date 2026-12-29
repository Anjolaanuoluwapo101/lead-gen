"""Routes that spend money, scrape, or act for a seller must check the caller.

Until this file's fix, these routes never asked who was calling: with
AUTH_REQUIRED=true an anonymous request still reached the scraper, the LLM, or
the campaign writer. The two that name a seller in the body were worse: a
tenant could pass another seller's id and act as them.

Each behaviour is asserted under both AUTH_REQUIRED settings. With the flag off
the API stays open by design (n8n depends on it), so those tests pin that the
gate does not fire there.
"""

import pytest

import app as app_module
import auth
import lead_engine

MINE = "11111111-1111-1111-1111-111111111111"
THEIRS = "22222222-2222-2222-2222-222222222222"
TOKEN = "s3cret"

# Every POST route that did not check the caller before this fix. The bodies are
# deliberately empty or minimal: an unauthenticated request must be refused
# before any validation runs, so a 400 here would mean the gate did not fire.
UNGUARDED_ROUTES = [
    "/yellowpages",
    "/googlemaps",
    "/places",
    "/score",
    "/campaign",
    "/location",
    "/location/search",
    "/email",
    "/draft",
]


@pytest.fixture
def client():
    app_module.app.config["TESTING"] = True
    return app_module.app.test_client()


@pytest.fixture(autouse=True)
def _clean_auth(monkeypatch):
    auth.clear_cache()
    monkeypatch.delenv("SERVICE_TOKEN", raising=False)
    yield
    auth.clear_cache()


def _auth_on(monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "true")


def _auth_off(monkeypatch):
    monkeypatch.setenv("AUTH_REQUIRED", "false")


def _as_tenant(monkeypatch, seller_id=MINE):
    """A browser: a bearer token that verifies, belonging to `seller_id`."""
    monkeypatch.setattr(auth, "verify_token",
                        lambda token, client=None: {"id": "u-1",
                                                    "email": "me@example.com"})
    monkeypatch.setattr(auth, "seller_for_user", lambda user: seller_id)
    return {"Authorization": "Bearer anything"}


def _as_operator(monkeypatch):
    """n8n: the platform service token."""
    monkeypatch.setenv("SERVICE_TOKEN", TOKEN)
    return {"X-Service-Token": TOKEN}


def _only_call(reached, name):
    """The kwargs of the single recorded call to `name`."""
    calls = [kwargs for n, _args, kwargs in reached if n == name]
    assert len(calls) == 1, calls
    return calls[0]


def _stub_all_side_effects(monkeypatch):
    """Make a request that passes the gate return without touching the network.

    The point of these tests is the gate, so anything behind it is replaced by a
    stub that records it was reached."""
    reached = []

    def record(name, value=None):
        def _fn(*args, **kwargs):
            reached.append((name, args, kwargs))
            return value if value is not None else {"ok": True}
        return _fn

    monkeypatch.setattr(app_module.lead_engine, "run_campaign",
                        record("run_campaign", {"ok": True}))
    monkeypatch.setattr(app_module.draft_compose, "compose_draft",
                        record("compose_draft", {"ok": True}))
    monkeypatch.setattr(app_module.dataforseo, "lookup_location",
                        record("lookup_location", {}))
    monkeypatch.setattr(app_module.dataforseo, "search_locations",
                        record("search_locations", {}))
    monkeypatch.setattr(app_module, "run_script",
                        lambda *a, **k: (reached.append(("run_script", a, k))
                                         or (0, "", "")))
    monkeypatch.setattr(app_module, "get_llm",
                        lambda cfg: reached.append(("get_llm", (cfg,), {})))
    return reached


# --- anonymous callers are refused when AUTH_REQUIRED is on ---------------- #

@pytest.mark.parametrize("path", UNGUARDED_ROUTES)
def test_an_anonymous_caller_is_refused_when_auth_is_required(
        client, monkeypatch, path):
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    resp = client.post(path, json={})
    assert resp.status_code == 401, resp.get_data(as_text=True)
    assert reached == []


@pytest.mark.parametrize("path", UNGUARDED_ROUTES)
def test_an_anonymous_caller_is_still_admitted_when_auth_is_off(
        client, monkeypatch, path):
    """AUTH_REQUIRED=false is the documented open posture. Refusing here would
    break the n8n workflows that send no credential."""
    _auth_off(monkeypatch)
    _stub_all_side_effects(monkeypatch)
    resp = client.post(path, json={})
    assert resp.status_code != 401, resp.get_data(as_text=True)


# --- a forged or expired bearer token is refused on every route ------------ #

@pytest.mark.parametrize("path", UNGUARDED_ROUTES)
def test_a_bad_bearer_token_is_refused_even_with_auth_off(
        client, monkeypatch, path):
    """A malformed token must never fall through to the default tenant."""
    _auth_off(monkeypatch)
    _stub_all_side_effects(monkeypatch)
    monkeypatch.setattr(auth, "verify_token", lambda token, client=None: None)
    resp = client.post(path, json={},
                       headers={"Authorization": "Bearer forged"})
    assert resp.status_code == 401, resp.get_data(as_text=True)


# --- the platform (service token) is admitted -------------------------------- #

@pytest.mark.parametrize("path", UNGUARDED_ROUTES)
def test_the_service_token_is_admitted_when_auth_is_required(
        client, monkeypatch, path):
    """Gating first would 401 every n8n workflow the moment the flag flips."""
    _auth_on(monkeypatch)
    _stub_all_side_effects(monkeypatch)
    headers = _as_operator(monkeypatch)
    resp = client.post(path, json={}, headers=headers)
    assert resp.status_code != 401, resp.get_data(as_text=True)


# --- /campaign: the seller in the body must be the caller's ----------------- #

def test_a_tenant_cannot_run_a_campaign_for_another_seller(
        client, monkeypatch):
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    headers = _as_tenant(monkeypatch, MINE)
    resp = client.post("/campaign", json={"seller_id": THEIRS},
                       headers=headers)
    assert resp.status_code == 403, resp.get_data(as_text=True)
    assert not [r for r in reached if r[0] == "run_campaign"]


def test_a_tenant_campaign_runs_as_themselves_when_no_seller_is_named(
        client, monkeypatch):
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    headers = _as_tenant(monkeypatch, MINE)
    resp = client.post("/campaign", json={}, headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    kwargs = _only_call(reached, "run_campaign")
    assert kwargs["seller_id"] == MINE


def test_a_tenant_may_name_their_own_seller_for_a_campaign(client, monkeypatch):
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    headers = _as_tenant(monkeypatch, MINE)
    resp = client.post("/campaign", json={"seller_id": MINE}, headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    kwargs = _only_call(reached, "run_campaign")
    assert kwargs["seller_id"] == MINE


def test_the_platform_may_run_a_campaign_for_any_seller(client, monkeypatch):
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    headers = _as_operator(monkeypatch)
    resp = client.post("/campaign", json={"seller_id": THEIRS},
                       headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    kwargs = _only_call(reached, "run_campaign")
    assert kwargs["seller_id"] == THEIRS


def test_auth_off_keeps_the_body_seller_for_a_campaign(client, monkeypatch):
    """The permissive path is unchanged: n8n names the seller and it is used."""
    _auth_off(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    resp = client.post("/campaign", json={"seller_id": THEIRS})
    assert resp.status_code == 200, resp.get_data(as_text=True)
    kwargs = _only_call(reached, "run_campaign")
    assert kwargs["seller_id"] == THEIRS


# --- /draft: a tenant may not draft as another seller ---------------------- #

def test_a_tenant_cannot_draft_as_another_seller(client, monkeypatch):
    """The hole this closes: the body seller_id picked the identity whose resume,
    brand and provider keys the draft used. A tenant could name a seller who owns
    the campaign and draft with their credentials."""
    _auth_on(monkeypatch)
    reached = _stub_all_side_effects(monkeypatch)
    monkeypatch.setattr(app_module.supabase_store, "configured",
                        lambda: True)
    headers = _as_tenant(monkeypatch, MINE)
    resp = client.post("/draft", json={"lead_id": "lead-1",
                                       "seller_id": THEIRS},
                       headers=headers)
    assert resp.status_code == 403, resp.get_data(as_text=True)
    assert not [r for r in reached if r[0] == "compose_draft"]


def test_the_platform_may_draft_for_any_seller(client, monkeypatch):
    """n8n's form names the seller; that must keep working under the gate."""
    _auth_on(monkeypatch)
    monkeypatch.setattr(app_module.supabase_store, "configured",
                        lambda: True)
    monkeypatch.setattr(app_module.leads_read, "read_lead",
                        lambda lead_id: {"id": lead_id, "campaign_id": "c-1"})
    monkeypatch.setattr(app_module.leads_read, "read_campaign_niche",
                        lambda cid: ("niche", THEIRS))
    monkeypatch.setattr(app_module, "_seller_owns_campaign",
                        lambda sid, cid: sid == THEIRS)
    reached = _stub_all_side_effects(monkeypatch)
    headers = _as_operator(monkeypatch)
    resp = client.post("/draft", json={"lead_id": "lead-1",
                                       "seller_id": THEIRS},
                       headers=headers)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert [r for r in reached if r[0] == "compose_draft"]
