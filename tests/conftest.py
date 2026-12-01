import pytest
import responses

from hda import api

BASE = "https://hda.test/hda-broker/"
API = "https://hda.test/hda-broker/api/v1"
TOKEN_URL = "https://hda.test/identity/gettoken"
REFRESH_URL = "https://hda.test/hda-broker/refreshtoken"

TOKEN_PAYLOAD = {"access_token": "AT", "refresh_token": "RT", "expires_in": 3600}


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
