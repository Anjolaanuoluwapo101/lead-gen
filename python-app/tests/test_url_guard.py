"""The /email route fetches a caller's URL. It must not reach the server's own
network, not by a direct address, not by a hostname that resolves there, and
not by a redirect from a public page. Certificate checks must stay on.

DNS is faked throughout: these tests say what the guard decides, not what the
network does.
"""

import socket

import pytest

import app as app_module
import auth
import email_scraper
import url_guard

PUBLIC_IP = "93.184.216.34"


def _fake_dns(monkeypatch, table):
    """Resolve names from `table`; an unknown name fails like a real lookup."""
    def getaddrinfo(host, *args, **kwargs):
        if host not in table:
            raise socket.gaierror(-2, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))
                for ip in table[host]]
    monkeypatch.setattr(url_guard.socket, "getaddrinfo", getaddrinfo)


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    _fake_dns(monkeypatch, {
        "example.com": [PUBLIC_IP],
        "localhost": ["127.0.0.1"],
        "internal.example": ["10.0.0.5"],
        "mixed.example": [PUBLIC_IP, "192.168.1.9"],
        "metadata.example": ["169.254.169.254"],
    })


# --- what the guard refuses ----------------------------------------------- #

@pytest.mark.parametrize("url", [
    "file:///etc/passwd",
    "ftp://example.com/",
    "gopher://example.com/",
    "http:///no-host",
    "http://127.0.0.1/",
    "http://127.0.0.1:8080/admin",
    "http://10.0.0.1/",
    "http://192.168.0.10/",
    "http://172.16.5.5/",
    "http://169.254.169.254/latest/meta-data/",
    "http://0.0.0.0/",
    "http://[::1]/",
    "http://localhost/",
    "http://internal.example/",
    "http://metadata.example/",
    "http://mixed.example/",   # one public and one private address is still a no
    "http://no-such-host.invalid/",
])
def test_internal_and_unresolvable_urls_are_refused(url):
    with pytest.raises(url_guard.UnsafeURL):
        url_guard.assert_public_url(url)


def test_a_public_url_is_allowed():
    assert url_guard.assert_public_url("https://example.com/contact") == \
        "https://example.com/contact"


def test_a_public_literal_address_is_allowed():
    assert url_guard.assert_public_url("http://93.184.216.34/") == \
        "http://93.184.216.34/"


# --- the route refuses before anything is fetched -------------------------- #

@pytest.fixture
def client(monkeypatch):
    app_module.app.config["TESTING"] = True
    monkeypatch.setenv("AUTH_REQUIRED", "false")
    auth.clear_cache()
    yield app_module.app.test_client()
    auth.clear_cache()


@pytest.mark.parametrize("url", [
    "http://169.254.169.254/latest/meta-data/",
    "http://127.0.0.1:5000/health",
    "file:///etc/passwd",
])
def test_the_email_route_refuses_internal_urls_without_fetching(
        client, monkeypatch, url):
    ran = []
    monkeypatch.setattr(app_module, "run_script",
                        lambda *a, **k: ran.append(a) or (0, "", ""))
    resp = client.post("/email", json={"url": url})
    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert "refused" in resp.get_json()["error"]
    assert ran == [], "the scraper must not be started for a refused URL"


# --- the fetcher checks every redirect hop --------------------------------- #

class _Recorder:
    """A backend that serves a scripted sequence of responses and records the
    URL of every request it was asked to make."""

    __name__ = "_fake_backend"

    def __init__(self, responses):
        self.responses = list(responses)
        self.requested = []

    def __call__(self, url, proxy, referer):
        self.requested.append(url)
        return self.responses.pop(0)


def _fetcher_with(backend):
    f = email_scraper.Fetcher(verbose=False, max_retries=1)
    f._backends = lambda: [backend]
    return f


def test_a_redirect_into_a_private_address_is_not_followed():
    backend = _Recorder([("", 302, "http://127.0.0.1/admin")])
    text, status = _fetcher_with(backend).get("https://example.com/")
    assert (text, status) == (None, None)
    assert backend.requested == ["https://example.com/"], \
        "the private hop must never be requested"


def test_a_redirect_to_a_public_page_is_followed():
    page = "<html><body>" + "Contact us about your project. " * 20 + "</body></html>"
    backend = _Recorder([("", 301, "/contact"), (page, 200, None)])
    text, status = _fetcher_with(backend).get("https://example.com/")
    assert status == 200 and "Contact us" in text
    assert backend.requested == ["https://example.com/",
                                 "https://example.com/contact"]


def test_a_redirect_loop_is_stopped():
    loop = [("", 302, "https://example.com/again")] * (email_scraper.MAX_REDIRECTS + 2)
    backend = _Recorder(loop)
    assert _fetcher_with(backend).get("https://example.com/") == (None, None)
    assert len(backend.requested) <= email_scraper.MAX_REDIRECTS + 1


def test_the_starting_url_is_checked_before_any_request():
    backend = _Recorder([])
    assert _fetcher_with(backend).get("http://169.254.169.254/") == (None, None)
    assert backend.requested == []


# --- certificate checks stay on -------------------------------------------- #

class _SSLFailingSession:
    def __init__(self):
        self.verify_values = []

    def get(self, url, **kwargs):
        self.verify_values.append(kwargs.get("verify"))
        raise email_scraper.py_requests.exceptions.SSLError("bad certificate")


def test_an_ssl_error_is_not_retried_without_verification(monkeypatch):
    f = email_scraper.Fetcher(verbose=False, max_retries=1)
    session = _SSLFailingSession()
    f._session = session
    monkeypatch.setattr(email_scraper, "HAS_CURL_CFFI", False)
    f._scraper = None
    assert f._try_backends("https://example.com/", None, None) == (None, None)
    assert session.verify_values == [True], \
        "the only attempt must verify the certificate"
