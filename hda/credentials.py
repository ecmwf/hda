# Copyright 2026 European Centre for Medium-Range Weather Forecasts (ECMWF)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
# In applying this licence, ECMWF does not waive the privileges and immunities
# granted to it by virtue of its status as an intergovernmental organisation nor
# does it submit to any jurisdiction.

"""Interactive set-up of the HDA credentials.

The approach (plain-text prompt in a terminal, styled message in notebooks,
hidden password input) is adapted from earthkit-data's ``sources/prompt.py``
(https://github.com/ecmwf/earthkit-data, Apache-2.0).
"""

from __future__ import annotations

import getpass
import html
import logging
import os
import sys

from hda.api import (
    BROKER_URL,
    AuthenticationError,
    Client,
    Configuration,
    ConfigurationError,
    read_config,
    write_config_value,
)

__all__ = ["is_interactive", "login", "prompt_allowed"]

logger = logging.getLogger(__name__)

REGISTER_URL = "https://data.wekeo.copernicus.eu/register/"
MAX_ATTEMPTS = 3

MESSAGE = (
    "Enter your WEkEO, EUMETSAT or CMEMS username and password.\n"
    "They will be checked, then saved to {path}.\n"
    "No account yet? Register at {register_url}\n"
    "To skip this prompt, pass the credentials to hda.Configuration, "
    "set HDA_USER and HDA_PASSWORD, or set HDA_NO_PROMPT=1."
)

HTML_MESSAGE = """
<div style="border: 1px solid #c9a400; background-color: #fff6cc; color: #222;
     margin: 0.5em 0; padding: 0.5em 0.8em; line-height: 1.5;">
<b>WEkEO HDA login</b><br>
{lines}
</div>
"""


def default_config_path() -> str:
    """The configuration file used when none is given: ``$HDA_RC`` or ``~/.hdarc``."""
    return os.environ.get("HDA_RC", os.path.expanduser("~/.hdarc"))


def _in_notebook() -> bool:
    """True inside a Jupyter (IPython kernel) session, where stdin is not a TTY."""
    ipython = sys.modules.get("IPython")
    if ipython is None:
        return False
    try:
        shell = ipython.get_ipython()
    except Exception:
        return False
    return shell is not None and getattr(shell, "kernel", None) is not None


def is_interactive() -> bool:
    """True when a person can answer a prompt: a terminal or a notebook."""
    try:
        if sys.stdin is not None and sys.stdin.isatty():
            return True
    except (AttributeError, ValueError):  # replaced or closed stdin
        pass
    return _in_notebook()


def prompt_allowed() -> bool:
    """Whether missing credentials may be asked for automatically."""
    if os.environ.get("HDA_NO_PROMPT", "").strip().lower() not in (
        "",
        "0",
        "false",
        "no",
    ):
        return False
    return is_interactive()


def _show_message(path: str) -> None:
    text = MESSAGE.format(path=path, register_url=REGISTER_URL)
    if _in_notebook():
        from IPython.display import HTML, display

        lines = "<br>".join(html.escape(line) for line in text.splitlines())
        display(HTML(HTML_MESSAGE.format(lines=lines)))
    else:
        print(text)


def _ask(default_user: str | None) -> tuple[str, str]:
    suffix = f" [{default_user}]" if default_user else ""
    user = input(f"Username{suffix}: ").strip() or (default_user or "")
    if not user:
        raise ConfigurationError("Login cancelled: no username given")
    password = getpass.getpass("Password: ")
    return user, password


def _check(user: str, password: str, url: str, verify: bool) -> str | None:
    """Request a token with the given credentials. Returns the federated origin that
    accepted them, or raises ConfigurationError if they are invalid."""
    config = Configuration(
        url=url,
        user=user,
        password=password,
        verify=verify,
        path=os.devnull,
        prompt=False,
    )
    client = Client(config=config)
    try:
        _ = client.token
    except AuthenticationError as e:
        raise ConfigurationError("Invalid username or password") from e
    return client._origin


def _save(path: str, user: str, password: str, origin: str | None) -> None:
    """Store the credentials, creating the file readable by its owner only."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)

    try:
        # Created with restricted permissions from the start (no chmod window)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        os.close(fd)

    for key, value in (("user", user), ("password", password), ("origin", origin)):
        write_config_value(path, key, value)

    if os.name == "posix":
        os.chmod(path, 0o600)


def login(
    path: str | None = None,
    *,
    url: str | None = None,
    verify: bool = True,
    force: bool = False,
) -> Configuration:
    """Ask for the HDA credentials, check them and save them to the configuration file.

    The username and password are checked against the service before being saved,
    together with the federated origin (EUMETSAT, CMEMS) they belong to.
    Other lines already in the file are kept.

    :param path: The configuration file. Defaults to ``$HDA_RC`` or ``~/.hdarc``.
    :type path: str, optional
    :param url: The base API URL, only for testing purposes.
    :type url: str, optional
    :param verify: Whether to verify the SSL certificate.
    :type verify: bool, optional
    :param force: Ask again even if the file already holds credentials.
    :type force: bool, optional

    :return: A :class:`hda.api.Configuration` with the new credentials.
    :raises ConfigurationError: if the credentials are still invalid after
        a few attempts, or the login is cancelled.
    """
    path = os.path.expanduser(path or default_config_path())
    url = url or BROKER_URL
    stored = read_config(path) if os.path.isfile(path) else {}

    if stored.get("user") and stored.get("password") and not force:
        print(f"Credentials for {stored['user']} are already stored in {path}. Use force=True to replace them.")
        return Configuration(
            url=url,
            user=stored["user"],
            password=stored["password"],
            verify=verify,
            path=path,
        )

    _show_message(path)

    for attempt in range(1, MAX_ATTEMPTS + 1):
        user, password = _ask(stored.get("user"))
        try:
            origin = _check(user, password, url, verify)
            break
        except ConfigurationError as e:
            remaining = MAX_ATTEMPTS - attempt
            if not remaining:
                raise ConfigurationError(f"{e}. Login aborted after {MAX_ATTEMPTS} attempts.") from e
            print(f"{e}, please try again ({remaining} attempt{'s' if remaining > 1 else ''} left).")

    try:
        _save(path, user, password, origin)
        print(f"Credentials saved to {path}")
    except OSError as e:
        logger.warning(
            "Could not save the credentials to %s: %s. They are used for this session only.",
            path,
            e,
        )

    config = Configuration(url=url, user=user, password=password, verify=verify, path=path, prompt=False)
    config.origin = origin
    return config
