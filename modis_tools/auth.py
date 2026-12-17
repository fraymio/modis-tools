"""Modis authentication functions."""

import stat
from datetime import datetime
from netrc import netrc
from pathlib import Path
from typing import Optional, Union

import requests
from requests import sessions
from requests.auth import AuthBase, HTTPBasicAuth

from .constants.urls import URLs

EDL_TOKEN_TIMEOUT = 30


class BearerAuth(AuthBase):
    """Send an Earthdata Login user token as `Authorization: Bearer <token>`.

    Set as `session.auth`, it is applied to the first request only. When a
    download redirects to another host (e.g. a presigned S3 URL), requests
    strips the header, so the token never leaves Earthdata.
    """

    def __init__(self, token: str):
        self.token = token

    def __call__(self, request):
        request.headers["Authorization"] = f"Bearer {self.token}"
        return request


def fetch_earthdata_token(
    username: str, password: str, timeout: float = EDL_TOKEN_TIMEOUT
) -> str:
    """Return an Earthdata Login user token, creating one if none exists.

    Tokens last 60 days and a user may hold at most two, so this reuses an
    existing token rather than creating a new one.
    """
    resp = requests.post(
        f"https://{URLs.URS.value}/api/users/find_or_create_token",
        auth=HTTPBasicAuth(username, password),
        headers={"Accept": "application/json"},
        timeout=timeout,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


class ModisSession:
    """Auth session for querying and downloading MODIS data.

    Credentials are used in this order: `auth`, `token` (an Earthdata
    Login user token, see `fetch_earthdata_token`), `username` and
    `password`, then the Earthdata entry in `~/.netrc`.
    """

    session: sessions.Session

    def __init__(
        self,
        username: Optional[str] = None,
        password: Optional[str] = None,
        auth: Optional[HTTPBasicAuth] = None,
        token: Optional[str] = None,
    ):
        self.username = username
        self.password = password
        self.session = sessions.Session()
        if auth:
            self.session.auth = auth
        elif token:
            self.session.auth = BearerAuth(token)
        elif username is not None and password is not None:
            self.session.auth = HTTPBasicAuth(username, password)
        else:
            try:
                username, _, password = netrc().authenticators(URLs.URS.value)
            except FileNotFoundError:
                raise Exception(
                    (
                        "Unable to create authenticated session."
                        "Likely that username and password not found"
                    )
                )

            self.session.auth = HTTPBasicAuth(username, password)

    @property
    def uses_token(self) -> bool:
        """Whether requests authenticate with an Earthdata Login user token."""
        return isinstance(self.session.auth, BearerAuth)

    def __enter__(self):
        return self.session

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.session.close()


def has_download_cookies(session):
    """Check if session has valid cookies for CMR API using assertions."""
    cookies = {cookie.name: cookie for cookie in session.cookies}
    try:
        logged_in = cookies["urs_user_already_logged"]
        assert logged_in.domain == URLs.EARTHDATA.value
        assert datetime.fromtimestamp(logged_in.expires) > datetime.now()
        assert logged_in.value == "yes"
        if "DATA" in cookies:
            # specific to the cookies for LP DAAC source
            data = cookies["DATA"]
            assert data.domain == URLs.RESOURCE.value
        elif "CIsForCookie_OPS" in cookies:
            data = cookies["CIsForCookie_OPS"]
            # specific to the cookies for NSIDC DAAC source
            assert data.domain == URLs.NSIDC_RESOURCE.value
        else:
            raise KeyError(
                "Data source not recognized. Please open an issue informing us of the desired data source."
            )

        gui = cookies["_urs-gui_session"]
        assert gui.domain == URLs.URS.value
        assert datetime.fromtimestamp(gui.expires) > datetime.now()

        return True
    except (KeyError, AssertionError):
        return False


def _write_netrc(file: Union[str, Path], permissions: dict):
    with open(file, "w") as handle:
        for host, (un, _, pw) in permissions.items():
            domain = "default" if host == "default" else f"machine {host}"
            handle.write(f"{domain}\nlogin {un}\npassword {pw}\n")


def add_earthdata_netrc(username: str, password: str, update: bool = True):
    """Write Modis permissions to netrc file.

    :param username Earthdata account username
    :type str

    :param password Earthdata account password
    :type str

    :param update whether to update if Earthdata entry already exists in netrc
    :type bool, default True
    """
    netrc_file = Path.home() / ".netrc"
    permissions = {}
    if netrc_file.exists():
        existing = netrc().hosts
        if URLs.URS.value in existing and not update:
            return
        permissions = existing
    permissions[URLs.URS.value] = (username, None, password)
    _write_netrc(netrc_file, permissions)

    owner_read_write = stat.S_IFREG | stat.S_IRUSR | stat.S_IWUSR
    netrc_file.chmod(owner_read_write)  # Limit permissions to owner


def remove_earthdata_netrc():
    """
    Remove the netrc entry for Earthdata, if it exists.
    """
    netrc_file = Path.home() / ".netrc"
    if not netrc_file.exists():
        return
    existing = netrc().hosts
    existing.pop(URLs.URS.value, None)
    if not existing:
        netrc_file.unlink()
    else:
        _write_netrc(netrc_file, existing)
