import json
import os
import stat
import sys
import types
from unittest.mock import MagicMock

import pytest
import responses
from conftest import BASE, TOKEN_PAYLOAD, TOKEN_URL, reject

import hda
from hda import api, credentials

POSIX = os.name == "posix"


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def rc_path(isolated_env, tmp_path, monkeypatch):
    """The default configuration file for the test (HDA_RC), not created yet."""
    path = tmp_path / "hdarc"
    monkeypatch.setenv("HDA_RC", str(path))
    return path


class Answers(list):
    """Scripted (username, password) answers; `asked` records the username prompts shown."""

    def __init__(self):
        super().__init__()
        self.asked = []


@pytest.fixture
def answers(monkeypatch):
    queue = Answers()

    def fake_input(prompt):
        queue.asked.append(prompt)
        return queue[0][0]

    def fake_getpass(prompt):
        return queue.pop(0)[1]

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(credentials.getpass, "getpass", fake_getpass)
    return queue


@pytest.fixture
def identity(mocked):
    """Identity server accepting {(user, password, origin)} combinations."""
    accounts = set()

    def gettoken(request):
        body = json.loads(request.body)
        if (body["username"], body["password"], body.get("origin")) in accounts:
            return 200, {}, json.dumps(TOKEN_PAYLOAD)
        return reject(body.get("origin"))

    mocked.add_callback(responses.POST, TOKEN_URL, callback=gettoken)
    return accounts


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# --------------------------------------------------------------------------- environment detection


class TestInteractive:
    def test_terminal(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: True))
        assert credentials.is_interactive() is True

    def test_not_a_terminal(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: False))
        monkeypatch.delitem(sys.modules, "IPython", raising=False)
        assert credentials.is_interactive() is False

    def test_closed_or_missing_stdin(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", None)
        monkeypatch.delitem(sys.modules, "IPython", raising=False)
        assert credentials.is_interactive() is False

    def test_notebook(self, monkeypatch):
        monkeypatch.setattr(sys, "stdin", MagicMock(isatty=lambda: False))
        fake = types.ModuleType("IPython")
        fake.get_ipython = lambda: types.SimpleNamespace(kernel=object())
        monkeypatch.setitem(sys.modules, "IPython", fake)
        assert credentials.is_interactive() is True

    def test_ipython_without_kernel(self, monkeypatch):
        fake = types.ModuleType("IPython")
        fake.get_ipython = lambda: None
        monkeypatch.setitem(sys.modules, "IPython", fake)
        assert credentials._in_notebook() is False

    @pytest.mark.parametrize(("value", "allowed"), [("1", False), ("yes", False), ("0", True), ("", True)])
    def test_hda_no_prompt(self, monkeypatch, value, allowed):
        monkeypatch.setattr(credentials, "is_interactive", lambda: True)
        monkeypatch.setenv("HDA_NO_PROMPT", value)
        assert credentials.prompt_allowed() is allowed


# --------------------------------------------------------------------------- hda.login()


class TestLogin:
    def test_saves_checked_credentials(self, rc_path, answers, identity, capsys):
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))

        config = hda.login(str(rc_path), url=BASE)

        assert (config.user, config.password, config.origin) == ("me", "pw", None)
        assert rc_path.read_text() == "user: me\npassword: pw\n"
        assert f"saved to {rc_path}" in capsys.readouterr().out

    @pytest.mark.skipif(not POSIX, reason="POSIX permissions")
    def test_new_file_is_private(self, rc_path, answers, identity):
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))

        hda.login(str(rc_path), url=BASE)

        assert _mode(rc_path) == 0o600

    @pytest.mark.skipif(not POSIX, reason="POSIX permissions")
    def test_existing_file_is_made_private(self, rc_path, answers, identity):
        rc_path.write_text("url: x\n")
        rc_path.chmod(0o644)
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))

        hda.login(str(rc_path), url=BASE)

        assert _mode(rc_path) == 0o600

    def test_saves_federated_origin(self, rc_path, answers, identity):
        identity.add(("me", "pw", "cmems"))
        answers.append(("me", "pw"))

        config = hda.login(str(rc_path), url=BASE)

        assert config.origin == "cmems"
        assert rc_path.read_text() == "user: me\npassword: pw\norigin: cmems\n"

    def test_creates_missing_directories(self, isolated_env, tmp_path, answers, identity):
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))
        path = tmp_path / "a" / "b" / "hdarc"

        hda.login(str(path), url=BASE)

        assert path.is_file()

    def test_default_path_is_hda_rc(self, rc_path, answers, identity):
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))

        hda.login(url=BASE)

        assert rc_path.read_text() == "user: me\npassword: pw\n"

    def test_retries_invalid_credentials(self, rc_path, answers, identity, capsys):
        identity.add(("me", "pw", None))
        answers.extend([("me", "typo"), ("me", "pw")])

        hda.login(str(rc_path), url=BASE)

        assert "Invalid username or password, please try again (2 attempts left)" in capsys.readouterr().out
        assert rc_path.read_text() == "user: me\npassword: pw\n"

    def test_gives_up_after_max_attempts(self, rc_path, answers, identity):
        answers.extend([("me", "bad")] * credentials.MAX_ATTEMPTS)

        with pytest.raises(api.ConfigurationError, match="aborted after 3 attempts"):
            hda.login(str(rc_path), url=BASE)
        assert not rc_path.exists()

    def test_empty_username_cancels(self, rc_path, answers, mocked):
        answers.append(("", ""))
        with pytest.raises(api.ConfigurationError, match="cancelled"):
            hda.login(str(rc_path), url=BASE)
        assert not rc_path.exists()

    def test_service_errors_are_not_reported_as_bad_credentials(self, rc_path, answers, mocked):
        mocked.post(TOKEN_URL, status=503)
        answers.append(("me", "pw"))

        with pytest.raises(api.requests.HTTPError, match="503"):
            hda.login(str(rc_path), url=BASE)
        assert not rc_path.exists()

    def test_existing_credentials_are_kept(self, rc_path, answers, capsys):
        rc_path.write_text("user: me\npassword: pw\n")

        config = hda.login(str(rc_path), url=BASE)

        assert (config.user, config.password) == ("me", "pw")
        assert answers.asked == []  # no prompt
        assert "already stored" in capsys.readouterr().out

    def test_force_replaces_credentials_and_keeps_other_lines(self, rc_path, answers, identity):
        rc_path.write_text("# my settings\nuser: old\npassword: old\norigin: cmems\nverify: 0\n")
        identity.add(("new", "pw", None))
        answers.append(("new", "pw"))

        hda.login(str(rc_path), url=BASE, force=True)

        assert rc_path.read_text() == "# my settings\nverify: 0\nuser: new\npassword: pw\n"

    def test_stored_username_is_suggested(self, rc_path, answers, identity):
        rc_path.write_text("user: me\n")  # password missing
        identity.add(("me", "pw", None))
        answers.append(("", "pw"))  # just press Enter on the username

        config = hda.login(str(rc_path), url=BASE)

        assert answers.asked == ["Username [me]: "]
        assert config.user == "me"

    def test_save_failure_keeps_session_credentials(self, rc_path, answers, identity, monkeypatch, caplog):
        identity.add(("me", "pw", "eumetsat"))
        answers.append(("me", "pw"))
        monkeypatch.setattr(credentials, "_save", MagicMock(side_effect=PermissionError("read-only")))

        config = hda.login(str(rc_path), url=BASE)

        assert (config.user, config.origin) == ("me", "eumetsat")
        assert "used for this session only" in caplog.text

    def test_password_with_surrounding_spaces_is_not_saved(self, rc_path, answers, identity, caplog):
        identity.add(("me", " pw ", None))
        answers.append(("me", " pw "))

        config = hda.login(str(rc_path), url=BASE)

        assert config.password == " pw "
        assert not rc_path.exists()
        assert "used for this session only" in caplog.text

    def test_permission_failure_saves_nothing(self, rc_path, answers, identity, monkeypatch, caplog):
        rc_path.write_text("url: x\n")
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))
        monkeypatch.setattr(api.os, "chmod", MagicMock(side_effect=PermissionError("nope")))

        config = hda.login(str(rc_path), url=BASE)

        assert config.password == "pw"
        assert rc_path.read_text() == "url: x\n"
        assert "used for this session only" in caplog.text

    def test_notebook_message(self, rc_path, answers, identity, monkeypatch):
        shown = []
        display_mod = types.ModuleType("IPython.display")
        display_mod.HTML = lambda s: s
        display_mod.display = shown.append
        ipython = types.ModuleType("IPython")
        ipython.get_ipython = lambda: types.SimpleNamespace(kernel=object())
        ipython.display = display_mod
        monkeypatch.setitem(sys.modules, "IPython", ipython)
        monkeypatch.setitem(sys.modules, "IPython.display", display_mod)
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))

        hda.login(str(rc_path), url=BASE)

        assert len(shown) == 1
        assert "WEkEO HDA login" in shown[0]
        assert "HDA_NO_PROMPT=1" in shown[0]


# --------------------------------------------------------------------------- automatic prompt


class TestConfigurationPrompt:
    @pytest.fixture
    def interactive(self, monkeypatch):
        monkeypatch.delenv("HDA_NO_PROMPT")
        monkeypatch.setattr(credentials, "is_interactive", lambda: True)

    def test_prompts_when_credentials_are_missing(self, rc_path, interactive, answers, identity):
        identity.add(("me", "pw", "eumetsat"))
        answers.append(("me", "pw"))

        config = api.Configuration(url=BASE)

        assert (config.user, config.password, config.origin) == ("me", "pw", "eumetsat")
        assert config.path == str(rc_path)
        assert rc_path.read_text() == "user: me\npassword: pw\norigin: eumetsat\n"

    def test_uses_custom_path(self, isolated_env, tmp_path, interactive, answers, identity):
        identity.add(("me", "pw", None))
        answers.append(("me", "pw"))
        custom = tmp_path / "custom-rc"

        api.Configuration(url=BASE, path=str(custom))

        assert custom.read_text() == "user: me\npassword: pw\n"

    def test_prompt_false(self, rc_path, interactive, answers):
        with pytest.raises(api.ConfigurationError, match=r"hda\.login\(\)"):
            api.Configuration(url=BASE, prompt=False)
        assert answers.asked == []

    def test_hda_no_prompt(self, rc_path, monkeypatch, answers):
        monkeypatch.setattr(credentials, "is_interactive", lambda: True)
        # HDA_NO_PROMPT=1 is set for every test
        with pytest.raises(api.ConfigurationError, match=r"hda\.login\(\)"):
            api.Configuration(url=BASE)
        assert answers.asked == []

    def test_non_interactive(self, rc_path, monkeypatch, answers):
        monkeypatch.delenv("HDA_NO_PROMPT")
        monkeypatch.setattr(credentials, "is_interactive", lambda: False)
        with pytest.raises(api.ConfigurationError, match=r"hda\.login\(\)"):
            api.Configuration(url=BASE)
        assert answers.asked == []

    def test_no_prompt_when_credentials_are_given(self, rc_path, interactive, answers):
        api.Configuration(url=BASE, user="u", password="p")
        assert answers.asked == []
        assert not rc_path.exists()
