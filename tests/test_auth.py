import pytest
import requests

from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from modis_tools.auth import ModisSession, fetch_earthdata_token, has_download_cookies


class TestModisSession:
    def test_creates_session(self):
        modis = ModisSession("test user", "test password")
        assert modis.session

    def test_no_credentials_raises_exception(self):
        expected = Exception

        with pytest.raises(expected):
            ModisSession()


class TestDownloadCookies:
    @pytest.fixture()
    def session_with_cookies(self):
        modis = ModisSession("test user", "test password")

        time = datetime.now() + timedelta(hours=9)

        modis.session.cookies.set(
            "urs_user_already_logged",
            value="yes",
            domain=".earthdata.nasa.gov",
            expires=datetime.timestamp(time),
        )
        modis.session.cookies.set(
            "DATA", value="fake value,", domain="e4ftl01.cr.usgs.gov"
        )
        modis.session.cookies.set(
            "_urs-gui_session",
            value="fake value",
            domain="urs.earthdata.nasa.gov",
            expires=datetime.timestamp(time),
        )

        return modis.session

    def test_no_cookies_returns_false(self):
        modis = ModisSession("test user", "test password")

        expected = False

        assert has_download_cookies(modis.session) == expected

    def test_correct_cookies_return_true(self, session_with_cookies):
        expected = True

        assert has_download_cookies(session_with_cookies) == expected

    def test_expired_first_cookie_return_false(self, session_with_cookies):
        time = datetime.now() + timedelta(hours=-9)

        session_with_cookies.cookies.set(
            "urs_user_already_logged",
            value="yes",
            domain=".earthdata.nasa.gov",
            expires=datetime.timestamp(time),
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected

    def test_expired_gui_cookie_return_false(self, session_with_cookies):
        time = datetime.now() + timedelta(hours=-9)

        session_with_cookies.cookies.set(
            "_urs-gui_session",
            value="fake value",
            domain="urs.earthdata.nasa.gov",
            expires=datetime.timestamp(time),
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected

    def test_incorrect_earthdata_domain_return_false(self, session_with_cookies):
        time = datetime.now() + timedelta(hours=9)

        session_with_cookies.cookies.set(
            "urs_user_already_logged",
            value="yes",
            domain="wrong.url",
            expires=datetime.timestamp(time),
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected

    def test_logged_in_value_no_returns_false(self, session_with_cookies):
        time = datetime.now() + timedelta(hours=9)

        session_with_cookies.cookies.set(
            "urs_user_already_logged",
            value="no",
            domain=".earthdata.nasa.gov",
            expires=datetime.timestamp(time),
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected

    def test_incorrect_data_domain_returns_false(self, session_with_cookies):
        session_with_cookies.cookies.set(
            "DATA", value="fake value,", domain="wrong.url"
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected

    def test_incorrect_gui_domain_returns_false(self, session_with_cookies):
        time = datetime.now() + timedelta(hours=9)

        session_with_cookies.cookies.set(
            "_urs-gui_session",
            value="fake value",
            domain="wrong.url",
            expires=datetime.timestamp(time),
        )

        expected = False

        assert has_download_cookies(session_with_cookies) == expected


class TestTokenAuth:
    def test_token_sets_bearer_header(self):
        modis = ModisSession(token="abc")
        request = requests.Request("GET", "https://example.com").prepare()

        modis.session.auth(request)

        assert request.headers["Authorization"] == "Bearer abc"
        assert modis.uses_token

    def test_username_and_password_do_not_use_a_token(self):
        assert not ModisSession("user", "password").uses_token

    def test_token_is_dropped_on_redirect_to_another_host(self):
        modis = ModisSession(token="abc")
        modis.session.trust_env = False
        original = requests.Request(
            "GET", "https://data.lpdaac.earthdatacloud.nasa.gov/file.h5"
        ).prepare()
        modis.session.auth(original)
        redirect = requests.Response()
        redirect.request = original
        follow_up = original.copy()
        follow_up.prepare_url("https://bucket.s3.us-west-2.amazonaws.com/file.h5", {})

        modis.session.rebuild_auth(follow_up, redirect)

        assert "Authorization" not in follow_up.headers


class TestFetchEarthdataToken:
    def test_returns_the_access_token(self):
        response = Mock(json=Mock(return_value={"access_token": "tok"}))

        with patch("modis_tools.auth.requests.post", return_value=response) as post:
            token = fetch_earthdata_token("user", "password")

        assert token == "tok"
        assert post.call_args.args[0] == (
            "https://urs.earthdata.nasa.gov/api/users/find_or_create_token"
        )
        response.raise_for_status.assert_called_once()
