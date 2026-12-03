import json

import pytest
import responses

from hda import api

BASE = "https://hda.test/hda-broker/"
API = "https://hda.test/hda-broker/api/v1"
TOKEN_URL = "https://hda.test/identity/gettoken"
REFRESH_URL = "https://hda.test/hda-broker/refreshtoken"

TOKEN_PAYLOAD = {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}

# How the identity service actually rejects bad credentials, per account type
# (captured from the live service, Dec 2026)
INVALID_CREDENTIALS = {  # CMEMS: OAuth2 error wrapped as a JSON string in a 500
    "message": '{"error":"invalid_grant","error_description":"Invalid user credentials"}',
    "http_status_code": 500,
}
REJECTIONS = {
    # WEkEO: plain OAuth2 error
    None: (400, {"error_description": "Authentication failed for user", "error": "invalid_grant"}),
    # EUMETSAT: upstream 401 dumped as YAML in a 500
    "eumetsat": (
        500,
        {
            "message": '--- !<java.util.LinkedHashMap>\ntimestamp: "2026-12-02T10:32:53.272+00:00"\n'
            'status: 401\nerror: "Unauthorized"\npath: "/cas/oidc/oidcAccessToken"\n',
            "http_status_code": 500,
        },
    ),
    "cmems": (500, INVALID_CREDENTIALS),
}


def reject(origin):
    """A `responses` callback result rejecting the credentials as the live service does."""
    status, body = REJECTIONS[origin]
    return status, {"Content-Type": "application/json"}, json.dumps(body)


@pytest.fixture(autouse=True)
def _never_prompt(monkeypatch):
    """Tests must never block on a credentials prompt, even with `pytest -s` in a terminal."""
    monkeypatch.setenv("HDA_NO_PROMPT", "1")


@pytest.fixture
def no_sleep(monkeypatch):
    """Make retries and polling instantaneous."""
    sleeps = []
    monkeypatch.setattr(api.time, "sleep", sleeps.append)
    return sleeps


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    """No credentials from the environment or from ~/.hdarc."""
    for var in ("HDA_URL", "HDA_USER", "HDA_PASSWORD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HDA_RC", str(tmp_path / "no-hdarc"))


@pytest.fixture
def config(isolated_env):
    return api.Configuration(url=BASE, user="user", password="secret")


@pytest.fixture
def mocked():
    with responses.RequestsMock(assert_all_requests_are_fired=False) as rsps:
        yield rsps


@pytest.fixture
def client(config, mocked, no_sleep):
    """A client whose HTTP traffic goes to `mocked`, with a token endpoint ready."""
    mocked.post(TOKEN_URL, json=TOKEN_PAYLOAD)
    return api.Client(config=config, retry_max=3, sleep_max=1, progress=False)
