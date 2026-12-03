import json
import logging
import os
import stat
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
import responses
from conftest import API, BASE, INVALID_CREDENTIALS, REFRESH_URL, REJECTIONS, TOKEN_PAYLOAD, TOKEN_URL, reject

from hda import api

DOWNLOAD_URL = f"{API}/dataaccess/download"


# --------------------------------------------------------------------------- helpers


def _search_page(features, start, total=None, next_index=None):
    props = {"startIndex": start}
    if total is not None:
        props["totalResults"] = total
    if next_index is not None:
        props["nextIndex"] = next_index
    return {"features": features, "properties": props}


def _features(*ids, size=10):
    return [{"id": i, "properties": {"size": size, "location": f"loc-{i}"}} for i in ids]


def _mock_tac(mocked, dataset_id="EO:DS", terms=("T1",)):
    mocked.get(f"{API}/datasets/{dataset_id}", json={"terms": list(terms)})
    for t in terms:
        mocked.put(f"{API}/termsaccepted/{t}", json={})


def _mock_download(mocked, download_id="D1", body=b"0123456789", filename="product.zip", length=None):
    # The expected size comes from the HEAD response; the GET body may differ from it.
    disposition = {"content-disposition": f'attachment; filename="{filename}"'}
    length = str(len(body) if length is None else length)
    mocked.head(f"{DOWNLOAD_URL}/{download_id}", status=200, headers={**disposition, "Content-Length": length})
    mocked.get(f"{DOWNLOAD_URL}/{download_id}", body=body, headers=disposition)


# --------------------------------------------------------------------------- module helpers


def test_read_config(tmp_path):
    rc = tmp_path / "hdarc"
    rc.write_text(
        "url: https://x/\nuser: me\npassword: p:a:ss\nverify: 0\norigin: cmems\nother: ignored\nno colon here\n"
    )
    assert api.read_config(str(rc)) == {
        "url": "https://x/",
        "user": "me",
        "password": "p:a:ss",
        "verify": "0",
        "origin": "cmems",
    }


class TestWriteConfigValue:
    def test_appends_new_key(self, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\npassword: pw")  # no trailing newline
        api.write_config_value(str(rc), "origin", "eumetsat")
        assert rc.read_text() == "user: me\npassword: pw\norigin: eumetsat\n"

    def test_replaces_existing_key_and_keeps_other_lines(self, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("# my account\nuser: me\norigin: cmems\npassword: pw\n")
        api.write_config_value(str(rc), "origin", "eumetsat")
        assert rc.read_text() == "# my account\nuser: me\npassword: pw\norigin: eumetsat\n"

    def test_none_removes_key(self, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\norigin: cmems\npassword: pw\n")
        api.write_config_value(str(rc), "origin", None)
        assert rc.read_text() == "user: me\npassword: pw\n"

    def test_unchanged_file_is_not_rewritten(self, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\npassword: pw\n")
        mtime = rc.stat().st_mtime_ns
        api.write_config_value(str(rc), "origin", None)
        assert rc.stat().st_mtime_ns == mtime

    def test_creates_missing_file(self, tmp_path):
        rc = tmp_path / "hdarc"
        api.write_config_values(str(rc), {"user": "me", "origin": None})
        assert rc.read_text() == "user: me\n"

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_keeps_permissions(self, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\n")
        rc.chmod(0o644)
        api.write_config_value(str(rc), "origin", "cmems")
        assert stat.S_IMODE(rc.stat().st_mode) == 0o644

    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    def test_content_is_never_exposed_with_old_permissions(self, tmp_path, monkeypatch):
        rc = tmp_path / "hdarc"
        rc.write_text("url: x\n")
        rc.chmod(0o644)
        real_replace = os.replace
        seen = []

        def replace(src, dst):
            seen.append((stat.S_IMODE(os.stat(src).st_mode), Path(src).read_text()))
            real_replace(src, dst)

        monkeypatch.setattr(api.os, "replace", replace)
        api.write_config_values(str(rc), {"password": "secret"}, mode=0o600)

        assert seen == [(0o600, "url: x\npassword: secret\n")]
        assert stat.S_IMODE(rc.stat().st_mode) == 0o600

    def test_chmod_failure_writes_nothing(self, tmp_path, monkeypatch):
        rc = tmp_path / "hdarc"
        rc.write_text("url: x\n")
        monkeypatch.setattr(api.os, "chmod", MagicMock(side_effect=PermissionError("nope")))

        with pytest.raises(PermissionError):
            api.write_config_values(str(rc), {"password": "secret"}, mode=0o600)

        assert rc.read_text() == "url: x\n"
        assert os.listdir(tmp_path) == ["hdarc"]

    def test_failed_replace_keeps_original_and_cleans_up(self, tmp_path, monkeypatch):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\n")
        monkeypatch.setattr(api.os, "replace", MagicMock(side_effect=OSError("disk full")))

        with pytest.raises(OSError, match="disk full"):
            api.write_config_value(str(rc), "password", "pw")

        assert rc.read_text() == "user: me\n"
        assert os.listdir(tmp_path) == ["hdarc"]

    @pytest.mark.skipif(os.name != "posix", reason="symbolic links")
    def test_symlink_is_kept(self, tmp_path):
        target = tmp_path / "real_hdarc"
        target.write_text("user: me\n")
        link = tmp_path / "hdarc"
        link.symlink_to(target)

        api.write_config_value(str(link), "origin", "cmems")

        assert link.is_symlink()
        assert target.read_text() == "user: me\norigin: cmems\n"

    @pytest.mark.parametrize("value", [" pw", "pw ", "p\nw", "p\rw"])
    def test_rejects_values_that_cannot_be_read_back(self, tmp_path, value):
        rc = tmp_path / "hdarc"
        rc.write_text("user: me\n")
        with pytest.raises(ValueError, match="password cannot be stored"):
            api.write_config_value(str(rc), "password", value)
        assert rc.read_text() == "user: me\n"


def test_shorten():
    assert api.shorten({"a": 1}) == '{"a": 1}'
    long = api.shorten({"a": "x" * 200}, length=20)
    assert len(long) == 20
    assert long.endswith("...")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, "fallback"),
        ('attachment; filename="file.zip"', "file.zip"),
        ("attachment; filename=file.zip", "file.zip"),
    ],
)
def test_get_filename(header, expected):
    response = MagicMock()
    response.headers = {} if header is None else {"content-disposition": header}
    assert api.get_filename(response, "fallback") == expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [({"Content-Length": "42"}, 42), ({}, 7), ({"Content-Length": "n/a"}, 7)],
)
def test_get_content_size(headers, expected):
    response = MagicMock()
    response.headers = headers
    assert api.get_content_size(response, 7) == expected


class TestInitS3Client:
    def test_requires_boto3(self, monkeypatch):
        monkeypatch.setattr(api, "_HAS_S3", False)
        with pytest.raises(ImportError, match=r"hda\[s3\]"):
            api.init_s3_client("bucket", None)

    def test_requires_bucket(self, monkeypatch):
        monkeypatch.setattr(api, "_HAS_S3", True)
        with pytest.raises(ValueError, match="s3_bucket"):
            api.init_s3_client(None, None)

    def test_default_endpoint(self, monkeypatch):
        pytest.importorskip("boto3")
        boto_client = MagicMock()
        monkeypatch.setattr(api.boto3, "client", boto_client)
        assert api.init_s3_client("bucket", None, "AK", "SK") is boto_client.return_value
        boto_client.assert_called_once_with("s3", aws_access_key_id="AK", aws_secret_access_key="SK")

    def test_custom_endpoint(self, monkeypatch):
        pytest.importorskip("boto3")
        boto_client = MagicMock()
        monkeypatch.setattr(api.boto3, "client", boto_client)
        api.init_s3_client("bucket", "https://minio", s3_verify_ssl=False)
        boto_client.assert_called_once_with(
            "s3",
            aws_access_key_id=None,
            aws_secret_access_key=None,
            endpoint_url="https://minio",
            verify=False,
        )

    def test_botocore_error(self, monkeypatch):
        pytest.importorskip("boto3")
        monkeypatch.setattr(api.boto3, "client", MagicMock(side_effect=api.NoCredentialsError()))
        with pytest.raises(api.S3InitializeError, match="S3 initialization error"):
            api.init_s3_client("bucket", None)


class TestCompleteS3Upload:
    def test_success(self):
        s3 = MagicMock()
        api.complete_s3_upload(s3, "b", "k", "U", [{"PartNumber": 1}])
        s3.complete_multipart_upload.assert_called_once_with(
            Bucket="b", Key="k", UploadId="U", MultipartUpload={"Parts": [{"PartNumber": 1}]}
        )
        s3.abort_multipart_upload.assert_not_called()

    def test_failure_aborts(self):
        s3 = MagicMock()
        s3.complete_multipart_upload.side_effect = OSError("boom")
        with pytest.raises(RuntimeError, match="completion failed: boom"):
            api.complete_s3_upload(s3, "b", "k", "U", [])
        s3.abort_multipart_upload.assert_called_once_with(Bucket="b", Key="k", UploadId="U")


# --------------------------------------------------------------------------- Configuration


class TestConfiguration:
    def test_missing_credentials(self, isolated_env):
        with pytest.raises(api.ConfigurationError):
            api.Configuration()

    def test_defaults(self, isolated_env):
        config = api.Configuration(user="u", password="p")
        assert config.url == api.BROKER_URL
        assert config.verify is True

    def test_reads_hdarc_from_env_var(self, isolated_env, monkeypatch, tmp_path):
        rc = tmp_path / "custom-rc"
        rc.write_text("user: fileuser\npassword: filepass\n")
        monkeypatch.setenv("HDA_RC", str(rc))
        config = api.Configuration()
        assert (config.user, config.password) == ("fileuser", "filepass")


# --------------------------------------------------------------------------- Client basics


class TestFullUrl:
    def test_appends_api_prefix(self, client):
        assert client.full_url("datasets", "EO:X") == f"{API}/datasets/EO:X"

    def test_base_already_has_api_prefix(self, isolated_env):
        config = api.Configuration(url=API, user="u", password="p")
        assert api.Client(config=config).full_url("datasets") == f"{API}/datasets"

    def test_absolute_url_is_returned_as_is(self, client):
        assert client.full_url("https://elsewhere/x") == "https://elsewhere/x"


class TestToken:
    def test_new_token_is_cached(self, client, mocked):
        assert client.token == "AT"
        assert client.token == "AT"
        assert len([c for c in mocked.calls if c.request.url == TOKEN_URL]) == 1
        assert json.loads(mocked.calls[0].request.body) == {"username": "user", "password": "secret"}

    def test_federated_origins_are_tried_in_order(self, config, mocked, no_sleep):
        mocked.post(TOKEN_URL, status=401)
        mocked.post(TOKEN_URL, status=401)
        mocked.post(TOKEN_URL, json=TOKEN_PAYLOAD)
        client = api.Client(config=config)

        assert client.token == "AT"
        origins = [json.loads(c.request.body).get("origin") for c in mocked.calls]
        assert origins == [None, "eumetsat", "cmems"]

    def test_all_origins_rejected(self, config, mocked):
        mocked.post(TOKEN_URL, status=401)
        with pytest.raises(api.AuthenticationError, match="tried WEkEO, EUMETSAT and CMEMS accounts"):
            _ = api.Client(config=config).token

    def test_wrapped_invalid_credentials(self, config, mocked):
        # The identity service reports bad credentials as a 500 with a wrapped OAuth2 error
        mocked.post(TOKEN_URL, status=500, json=INVALID_CREDENTIALS)

        with pytest.raises(api.AuthenticationError) as exc:
            _ = api.Client(config=config).token

        assert str(exc.value) == ("Invalid user credentials for 'user' (tried WEkEO, EUMETSAT and CMEMS accounts)")
        assert isinstance(exc.value, api.ConfigurationError)  # existing handlers keep working
        assert len(mocked.calls) == 3

    def test_live_rejections_of_every_account_type(self, config, mocked):
        # Each origin rejects bad credentials differently (400, wrapped JSON, wrapped YAML)
        mocked.add_callback(responses.POST, TOKEN_URL, callback=lambda r: reject(json.loads(r.body).get("origin")))

        with pytest.raises(api.AuthenticationError) as exc:
            _ = api.Client(config=config).token

        assert str(exc.value) == "Invalid user credentials for 'user' (tried WEkEO, EUMETSAT and CMEMS accounts)"

    @pytest.mark.parametrize("origin", list(REJECTIONS))
    def test_each_account_type_rejection_is_recognised(self, origin):
        status, body = REJECTIONS[origin]
        response = MagicMock(status_code=status)
        response.json.return_value = body
        assert api.is_rejected(response)
        assert api.get_auth_error(response) is not None

    @pytest.mark.parametrize(
        ("body", "is_auth_error"),
        [
            ({"message": '{"status": 401, "error": "Unauthorized"}'}, True),  # upstream 401 as JSON
            ({"message": "---\nstatus: 403\nerror: Forbidden\n"}, True),  # upstream 403 as YAML
            ({"message": "---\nstatus: 500\nerror: Internal Server Error\n"}, False),
            ({"message": "Gateway timeout, status: 401 maybe"}, False),  # not a status line
            ({"message": '{"status": 502}'}, False),
            (["not", "a", "dict"], False),
        ],
    )
    def test_get_auth_error_wrapped_statuses(self, body, is_auth_error):
        response = MagicMock(status_code=500)
        response.json.return_value = body
        assert (api.get_auth_error(response) is not None) is is_auth_error

    def test_plain_oauth_error(self, config, mocked):
        mocked.post(TOKEN_URL, status=400, json={"error": "invalid_grant", "error_description": "Account disabled"})
        with pytest.raises(api.AuthenticationError, match="Account disabled for 'user'"):
            _ = api.Client(config=config).token

    @pytest.mark.parametrize(
        "body",
        [
            "",  # no body
            '{"message": "Internal error", "http_status_code": 500}',  # message is not JSON
            '{"message": "{\\"error\\":\\"server_error\\"}"}',  # not a credentials error
        ],
    )
    def test_service_errors_are_not_reported_as_bad_credentials(self, config, mocked, body):
        mocked.post(TOKEN_URL, status=500, body=body)
        with pytest.raises(requests.HTTPError, match="500"):
            _ = api.Client(config=config).token

    def test_service_error_on_one_origin_wins(self, config, mocked):
        # If any origin failed for another reason, the credentials may well be valid
        mocked.post(TOKEN_URL, status=500, json=INVALID_CREDENTIALS)
        mocked.post(TOKEN_URL, status=503)
        mocked.post(TOKEN_URL, status=500, json=INVALID_CREDENTIALS)

        with pytest.raises(requests.HTTPError, match="503"):
            _ = api.Client(config=config).token

    def test_error_payload(self, config, mocked):
        mocked.post(TOKEN_URL, json={"error": "invalid_grant", "error_description": "Bad credentials"})
        with pytest.raises(api.ConfigurationError, match="Bad credentials"):
            _ = api.Client(config=config).token

    def test_refresh_service_error_is_raised(self, client, mocked):
        mocked.post(REFRESH_URL, status=503)
        client._refresh_token = "RT"
        client._token_expiration = 0

        with pytest.raises(requests.HTTPError, match="503"):
            _ = client.token

    def test_expired_token_is_refreshed(self, client, mocked):
        mocked.post(REFRESH_URL, json={**TOKEN_PAYLOAD, "access_token": "AT2"})
        client._refresh_token = "RT"
        client._token_expiration = 0

        assert client.token == "AT2"
        assert mocked.calls[-1].request.url == REFRESH_URL
        assert mocked.calls[-1].request.body == "refresh_token=RT"

    @pytest.mark.parametrize(
        ("status", "body"),
        [(400, None), (403, None), (500, INVALID_CREDENTIALS)],
    )
    def test_rejected_refresh_falls_back_to_login(self, client, mocked, status, body):
        mocked.post(REFRESH_URL, status=status, json=body)
        client._refresh_token = "RT"
        client._token_expiration = 0

        assert client.token == "AT"
        assert [c.request.url for c in mocked.calls] == [REFRESH_URL, TOKEN_URL]


class TestTokenOrigin:
    """The federated origin that authenticates is cached for the session and in .hdarc."""

    @pytest.fixture
    def hdarc(self, isolated_env, tmp_path):
        rc = tmp_path / "hdarc"
        rc.write_text("user: user\npassword: secret\n")
        return rc

    @staticmethod
    def _login(client):
        client._token_expiration = None
        client._refresh_token = None
        return client.token

    @staticmethod
    def _origins(mocked):
        return [json.loads(c.request.body).get("origin") for c in mocked.calls if c.request.url == TOKEN_URL]

    @staticmethod
    def _register_account(mocked, accepted_origin):
        """Identity server that accepts the credentials for one origin only (None = WEkEO)."""

        def gettoken(request):
            origin = json.loads(request.body).get("origin")
            if origin == accepted_origin:
                return 200, {}, json.dumps(TOKEN_PAYLOAD)
            return reject(origin)

        mocked.add_callback(responses.POST, TOKEN_URL, callback=gettoken)

    def test_origin_is_cached_for_the_session(self, config, mocked):
        self._register_account(mocked, "eumetsat")
        client = api.Client(config=config)

        self._login(client)
        self._login(client)

        assert self._origins(mocked) == [None, "eumetsat", "eumetsat"]
        assert config.path is None  # nothing to write to

    def test_origin_is_written_to_hdarc(self, hdarc, mocked):
        self._register_account(mocked, "eumetsat")
        config = api.Configuration(url=BASE, path=str(hdarc))

        self._login(api.Client(config=config))

        assert hdarc.read_text() == "user: user\npassword: secret\norigin: eumetsat\n"

    def test_origin_is_read_from_hdarc(self, hdarc, mocked):
        hdarc.write_text("user: user\npassword: secret\norigin: eumetsat\n")
        self._register_account(mocked, "eumetsat")
        config = api.Configuration(url=BASE, path=str(hdarc))
        assert config.origin == "eumetsat"

        self._login(api.Client(config=config))

        assert self._origins(mocked) == ["eumetsat"]

    def test_stale_origin_falls_back_and_is_updated(self, hdarc, mocked):
        hdarc.write_text("user: user\npassword: secret\norigin: cmems\n")
        self._register_account(mocked, "eumetsat")
        config = api.Configuration(url=BASE, path=str(hdarc))

        self._login(api.Client(config=config))

        assert self._origins(mocked) == ["cmems", None, "eumetsat"]
        assert hdarc.read_text() == "user: user\npassword: secret\norigin: eumetsat\n"

    def test_stale_origin_is_removed_for_a_wekeo_account(self, hdarc, mocked):
        hdarc.write_text("user: user\npassword: secret\norigin: cmems\n")
        self._register_account(mocked, None)
        config = api.Configuration(url=BASE, path=str(hdarc))

        self._login(api.Client(config=config))

        assert self._origins(mocked) == ["cmems", None]
        assert hdarc.read_text() == "user: user\npassword: secret\n"

    def test_wekeo_account_leaves_hdarc_untouched(self, hdarc, mocked):
        self._register_account(mocked, None)
        config = api.Configuration(url=BASE, path=str(hdarc))

        self._login(api.Client(config=config))

        assert hdarc.read_text() == "user: user\npassword: secret\n"

    def test_hdarc_of_another_user_is_not_touched(self, hdarc, mocked):
        hdarc.write_text("user: someone-else\npassword: x\norigin: cmems\n")
        self._register_account(mocked, "eumetsat")
        config = api.Configuration(url=BASE, user="user", password="secret", path=str(hdarc))
        assert config.origin is None  # the stored origin is someone else's

        self._login(api.Client(config=config))

        assert self._origins(mocked) == [None, "eumetsat"]
        assert hdarc.read_text() == "user: someone-else\npassword: x\norigin: cmems\n"

    def test_write_failure_does_not_break_login(self, hdarc, mocked, monkeypatch, caplog):
        self._register_account(mocked, "eumetsat")
        monkeypatch.setattr(api, "write_config_value", MagicMock(side_effect=PermissionError("read-only")))
        client = api.Client(config=api.Configuration(url=BASE, path=str(hdarc)))

        with caplog.at_level(logging.WARNING):
            assert self._login(client) == "AT"
        assert "Could not store the authentication origin" in caplog.text
        assert client._origin == "eumetsat"


def test_session_has_bearer_token(client):
    assert client.session.headers["Authorization"] == "Bearer AT"


# --------------------------------------------------------------------------- robust()


class TestRobust:
    def test_retries_server_errors(self, client, mocked, no_sleep):
        mocked.get(f"{API}/datasets/X", status=503)
        mocked.get(f"{API}/datasets/X", json={"ok": True})

        assert client.get("datasets", "X") == {"ok": True}
        assert len(no_sleep) == 1

    def test_backoff_is_capped(self, client, mocked, no_sleep):
        client.retry_max = 4
        mocked.get(f"{API}/datasets/X", status=500)

        with pytest.raises(requests.HTTPError):
            client.get("datasets", "X")
        assert no_sleep == [10.0, 1, 1, 1]

    def test_retries_connection_errors(self, client, mocked, no_sleep):
        mocked.get(f"{API}/datasets/X", body=requests.ConnectionError("down"))
        mocked.get(f"{API}/datasets/X", json={"ok": True})

        assert client.get("datasets", "X") == {"ok": True}

    def test_forbidden_renews_token_and_retries_once(self, client, mocked, no_sleep):
        # Renewal goes through the refresh endpoint, since the client holds a refresh token
        mocked.post(REFRESH_URL, json={**TOKEN_PAYLOAD, "access_token": "AT2"})
        mocked.get(f"{API}/datasets/X", status=403)
        mocked.get(f"{API}/datasets/X", json={"ok": True})

        assert client.get("datasets", "X") == {"ok": True}

        gets = [c.request for c in mocked.calls if c.request.method == "GET"]
        assert [g.headers["Authorization"] for g in gets] == ["Bearer AT", "Bearer AT2"]
        assert no_sleep == []

    def test_persistent_forbidden_gives_up_after_one_retry(self, client, mocked, no_sleep):
        mocked.post(REFRESH_URL, json=TOKEN_PAYLOAD)
        mocked.get(f"{API}/datasets/X", status=403)

        with pytest.raises(requests.HTTPError, match="403"):
            client.get("datasets", "X")

        assert len([c for c in mocked.calls if c.request.method == "GET"]) == 2
        assert no_sleep == []

    def test_connection_errors_exhausted_raise(self, client, mocked, no_sleep):
        mocked.get(f"{API}/datasets/X", body=requests.ConnectionError("down"))

        with pytest.raises(requests.ConnectionError, match="down"):
            client.get("datasets", "X")
        assert len(no_sleep) == client.retry_max

    def test_quota_reached(self, client, mocked):
        mocked.get(f"{API}/datasets/X", status=429)
        with pytest.raises(api.QuotaReachedError):
            client.get("datasets", "X")

    def test_quota_warning(self, client, mocked):
        mocked.get(
            f"{API}/datasets/X",
            json={},
            headers={"X-Quota-Limit": "100", "X-Quota-Remaining": "5"},
        )
        with pytest.warns(UserWarning, match="5 requests remaining out of 100"):
            client.get("datasets", "X")

    def test_client_errors_are_not_retried(self, client, mocked, no_sleep):
        mocked.get(f"{API}/datasets/X", status=404)
        with pytest.raises(requests.HTTPError):
            client.get("datasets", "X")
        assert no_sleep == []


# --------------------------------------------------------------------------- HTTP verbs


def test_get_passes_query_params(client, mocked):
    mocked.get(f"{API}/datasets", json={"a": 1})
    assert client.get("datasets", q="x") == {"a": 1}
    assert mocked.calls[-1].request.url == f"{API}/datasets?q=x"


def test_post(client, mocked):
    mocked.post(f"{API}/x", json={"r": 2})
    assert client.post({"m": 1}, "x") == {"r": 2}
    assert json.loads(mocked.calls[-1].request.body) == {"m": 1}


def test_put(client, mocked):
    mocked.put(f"{API}/x", json={})
    assert client.put({"m": 1}, "x").status_code == 200


def test_head(client, mocked):
    mocked.head(f"{API}/x", status=202)
    assert client.head("x").status_code == 202


def test_dataset_and_metadata(client, mocked):
    mocked.get(f"{API}/datasets/EO:DS", json={"id": "EO:DS"})
    mocked.get(f"{API}/dataaccess/queryable/EO:DS", json={"properties": {}, "constraints": [1]})

    assert client.dataset("EO:DS") == {"id": "EO:DS"}
    assert client.metadata("EO:DS") == {"properties": {}}


def test_metadata_without_constraints(client, mocked):
    mocked.get(f"{API}/dataaccess/queryable/EO:DS", json={"properties": {}})
    assert client.metadata("EO:DS") == {"properties": {}}


def test_accept_tac(client, mocked):
    _mock_tac(mocked, terms=("T1", "T2"))
    client.accept_tac("EO:DS")
    puts = [c for c in mocked.calls if c.request.method == "PUT"]
    assert [c.request.url for c in puts] == [f"{API}/termsaccepted/T1", f"{API}/termsaccepted/T2"]
    assert json.loads(puts[0].request.body) == {"accepted": True}


# --------------------------------------------------------------------------- pagination


class TestSearch:
    def test_paginates_with_total_results(self, client, mocked):
        _mock_tac(mocked)
        url = f"{API}/dataaccess/search"
        mocked.post(url, json=_search_page(_features("a", "b"), start=0, total=3))
        mocked.post(url, json=_search_page(_features("c"), start=2, total=3))

        results = client.search({"dataset_id": "EO:DS"})

        assert [r["id"] for r in results.results] == ["a", "b", "c"]
        assert results.volume == 30
        assert results.dataset == "EO:DS"
        bodies = [json.loads(c.request.body) for c in mocked.calls if c.request.url == url]
        assert [b["startIndex"] for b in bodies] == [0, api.ITEMS_PER_PAGE]

    def test_limit(self, client, mocked):
        _mock_tac(mocked)
        url = f"{API}/dataaccess/search"
        mocked.post(url, json=_search_page(_features("a", "b"), start=0, total=10))
        mocked.post(url, json=_search_page(_features("c", "d"), start=2, total=10))

        results = client.search({"dataset_id": "EO:DS"}, limit=3)
        assert [r["id"] for r in results.results] == ["a", "b", "c"]

    def test_follows_next_index(self, client, mocked):
        _mock_tac(mocked)
        url = f"{API}/dataaccess/search"
        mocked.post(url, json=_search_page(_features("a"), start=0, next_index=1))
        mocked.post(url, json=_search_page(_features("b"), start=1, next_index=None))

        results = client.search({"dataset_id": "EO:DS"})
        assert [r["id"] for r in results.results] == ["a", "b"]

    def test_next_index_respects_limit(self, client, mocked):
        _mock_tac(mocked)
        url = f"{API}/dataaccess/search"
        mocked.post(url, json=_search_page(_features("a", "b"), start=0, next_index=2))
        mocked.post(url, json=_search_page(_features("c", "d"), start=2, next_index=4))
        mocked.post(url, json=_search_page(_features("e"), start=4, next_index=None))

        results = client.search({"dataset_id": "EO:DS"}, limit=1)
        assert [r["id"] for r in results.results] == ["a"]

    def test_converts_v1_queries(self, client, mocked):
        _mock_tac(mocked, dataset_id="EO:ESA:DAT:SENTINEL-1")
        mocked.post(f"{API}/dataaccess/search", json=_search_page([], start=0, total=0))

        results = client.search({"datasetId": "EO:ESA:DAT:SENTINEL-1:SAR"})
        assert results.dataset == "EO:ESA:DAT:SENTINEL-1"


def test_datasets_uses_get_pagination(client, mocked):
    mocked.get(f"{API}/datasets", json=_search_page([{"id": 1}, {"id": 2}], start=0, total=2))
    assert client.datasets() == [{"id": 1}, {"id": 2}]
    assert "startIndex=0" in mocked.calls[-1].request.url


# --------------------------------------------------------------------------- data order


class TestDataOrderRequest:
    def test_polls_until_ready(self, client, mocked, no_sleep):
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1"})
        mocked.head(f"{DOWNLOAD_URL}/D1", status=202)
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200)

        assert api.DataOrderRequest(client).run({"dataset_id": "EO:DS"}) == "D1"
        assert len(no_sleep) == 2

    def test_sleep_is_capped(self, client, mocked, no_sleep):
        client.sleep_max = 1.05
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1"})
        for _ in range(3):
            mocked.head(f"{DOWNLOAD_URL}/D1", status=202)
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200)

        api.DataOrderRequest(client).run({})
        assert max(no_sleep) == 1.05

    def test_failure(self, client, mocked):
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1", "message": "Order failed"})
        mocked.head(f"{DOWNLOAD_URL}/D1", status=204)

        with pytest.raises(api.RequestFailedError, match="Order failed"):
            api.DataOrderRequest(client).run({})


# --------------------------------------------------------------------------- SearchResults


class TestSearchResults:
    def test_volume_not_determined(self, client):
        results = api.SearchResults(client, [{"properties": {"size": 1}}, {"properties": {"size": "ND"}}], "D")
        assert results.volume == "ND"
        assert repr(results) == "SearchResults[items=2,volume=ND]"

    def test_repr(self, client):
        results = api.SearchResults(client, _features("a", "b", size=1024), "D")
        assert repr(results) == "SearchResults[items=2,volume=2KB]"

    def test_index_error(self, client):
        with pytest.raises(IndexError):
            api.SearchResults(client, [], "D")[0]

    def test_get_download_urls(self, client, mocked):
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1"})
        mocked.post(DOWNLOAD_URL, json={"download_id": "D2"})
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200)

        results = api.SearchResults(client, _features("a", "b", "c"), "EO:DS")
        assert results.get_download_urls(limit=1) == [f"{DOWNLOAD_URL}/D1"]
        order = json.loads(next(c for c in mocked.calls if c.request.url == DOWNLOAD_URL).request.body)
        assert order == {"dataset_id": "EO:DS", "product_id": "a", "location": "loc-a"}

    def test_get_download_urls_without_limit(self, client, mocked):
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1"})
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200)

        results = api.SearchResults(client, _features("a", "b"), "EO:DS")
        assert results.get_download_urls() == [f"{DOWNLOAD_URL}/D1"] * 2

    def test_download(self, client, mocked, tmp_path):
        _mock_tac(mocked)
        mocked.post(DOWNLOAD_URL, json={"download_id": "D1"})
        _mock_download(mocked, body=b"x" * 10)

        api.SearchResults(client, _features("a"), "EO:DS").download(str(tmp_path))

        assert (tmp_path / "product.zip").read_bytes() == b"x" * 10

    def test_download_failures_are_logged(self, client, caplog):
        results = api.SearchResults(client, _features("a"), "EO:DS")
        results._download = MagicMock(side_effect=RuntimeError("nope"))

        with caplog.at_level(logging.ERROR):
            results.download()
        assert "Download task failed" in caplog.text


# --------------------------------------------------------------------------- stream()


class TestStream:
    def test_to_local_file(self, client, mocked, tmp_path):
        _mock_download(mocked, body=b"abcdef")
        target = tmp_path / "sub" / "dir"

        assert client.stream("D1", 6, str(target)) == "product.zip"
        assert (target / "product.zip").read_bytes() == b"abcdef"

    def test_filename_falls_back_to_download_id(self, client, mocked, tmp_path):
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200, headers={"Content-Length": "3"})
        mocked.get(f"{DOWNLOAD_URL}/D1", body=b"abc")

        assert client.stream("D1", 3, str(tmp_path)) == "D1"

    def test_truncated_download(self, client, mocked, tmp_path):
        _mock_download(mocked, body=b"abc", length=10)

        with pytest.raises(api.DownloadSizeError, match="3 byte"):
            client.stream("D1", 10, str(tmp_path))

    def test_extra_bytes_are_logged(self, client, mocked, tmp_path, caplog):
        # Content-Length header deliberately smaller than the body
        _mock_download(mocked, body=b"abcdef", length=2)
        with caplog.at_level(logging.WARNING):
            client.stream("D1", 2, str(tmp_path))
        assert "extra 4" in caplog.text

    def test_request_errors_propagate(self, client, mocked, tmp_path):
        # The real error must not be masked by the cleanup of a response that never existed
        mocked.head(f"{DOWNLOAD_URL}/D1", status=200, headers={"Content-Length": "3"})
        mocked.get(f"{DOWNLOAD_URL}/D1", status=429)

        with pytest.raises(api.QuotaReachedError):
            client.stream("D1", 3, str(tmp_path))

    def test_head_failure(self, client, mocked, tmp_path):
        mocked.head(f"{DOWNLOAD_URL}/D1", status=404)
        with pytest.raises(requests.HTTPError):
            client.stream("D1", 3, str(tmp_path))

    @pytest.fixture
    def s3(self, monkeypatch):
        pytest.importorskip("boto3")
        s3 = MagicMock()
        s3.create_multipart_upload.return_value = {"UploadId": "U1"}
        s3.upload_part.side_effect = lambda **kw: {"ETag": f"etag-{kw['PartNumber']}"}
        monkeypatch.setattr(api.boto3, "client", lambda *_, **__: s3)
        return s3

    def test_to_s3_single_part(self, client, mocked, s3):
        _mock_download(mocked, body=b"abcdef")

        uri = client.stream("D1", 6, to_s3=True, s3_bucket="bkt", s3_key_prefix="/pre")

        assert uri == "s3://bkt/pre/product.zip"
        s3.create_multipart_upload.assert_called_once_with(Bucket="bkt", Key="pre/product.zip")
        s3.upload_part.assert_called_once_with(
            Bucket="bkt", Key="pre/product.zip", UploadId="U1", PartNumber=1, Body=b"abcdef"
        )
        s3.complete_multipart_upload.assert_called_once_with(
            Bucket="bkt",
            Key="pre/product.zip",
            UploadId="U1",
            MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": "etag-1"}]},
        )

    def test_to_s3_key_uses_forward_slashes_on_windows(self, client, mocked, s3, monkeypatch):
        import ntpath

        monkeypatch.setattr(api.os, "path", ntpath)  # behave like Windows
        _mock_download(mocked, body=b"abc")

        uri = client.stream("D1", 3, to_s3=True, s3_bucket="bkt", s3_key_prefix="a/b")

        assert uri == "s3://bkt/a/b/product.zip"

    def test_to_s3_multiple_parts(self, client, mocked, s3, monkeypatch):
        monkeypatch.setattr(api, "S3_MIN_PART_SIZE", 4)
        body = b"x" * (3 * 1024 * 1024 + 5)  # streamed in 1 MiB chunks -> 4 parts
        _mock_download(mocked, body=body)

        client.stream("D1", len(body), to_s3=True, s3_bucket="bkt")

        parts = s3.complete_multipart_upload.call_args.kwargs["MultipartUpload"]["Parts"]
        assert [p["PartNumber"] for p in parts] == [1, 2, 3, 4]
        assert b"".join(c.kwargs["Body"] for c in s3.upload_part.call_args_list) == body

    def test_to_s3_upload_failure_aborts(self, client, mocked, s3):
        _mock_download(mocked, body=b"abcdef")
        s3.upload_part.side_effect = OSError("network")

        with pytest.raises(api.DownloadSizeError):
            client.stream("D1", 6, to_s3=True, s3_bucket="bkt")
        s3.abort_multipart_upload.assert_called_once_with(Bucket="bkt", Key="product.zip", UploadId="U1")
        s3.complete_multipart_upload.assert_not_called()


def test_client_defaults_to_configuration(isolated_env, monkeypatch):
    monkeypatch.setenv("HDA_USER", "envuser")
    monkeypatch.setenv("HDA_PASSWORD", "envpass")
    client = api.Client()
    assert client.config.user == "envuser"
    assert client.config.url == api.BROKER_URL
