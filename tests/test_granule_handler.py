from pathlib import Path
from typing import Optional
from unittest.mock import patch

import pytest
import requests

from modis_tools.auth import ModisSession
from modis_tools.granule_handler import (
    EarthdataLoginError,
    GranuleHandler,
    IncompleteDownloadError,
)

URL = "https://data.lpdaac.earthdatacloud.nasa.gov/lp-prod-protected/X.002/X/X.h5"
S3_URL = "https://lp-prod-protected.s3.us-west-2.amazonaws.com/X.002/X/X.h5"
CONTENT = b"0123456789"


class FakeResponse:
    """Just enough of requests.Response for the download path."""

    def __init__(
        self,
        status_code: int = 200,
        body: bytes = CONTENT,
        headers: Optional[dict] = None,
        fail_after: Optional[int] = None,
        url: str = S3_URL,
    ):
        self.url = url
        self.status_code = status_code
        self.body = body
        self.headers = (
            headers if headers is not None else {"Content-Length": str(len(body))}
        )
        self.fail_after = fail_after
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)

    def iter_content(self, chunk_size=1):
        sent = 0
        for i in range(0, len(self.body), 2):
            if self.fail_after is not None and sent >= self.fail_after:
                raise requests.exceptions.ChunkedEncodingError("connection reset")
            chunk = self.body[i : i + 2]
            sent += len(chunk)
            yield chunk

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def partial(start: int, body: bytes = CONTENT) -> FakeResponse:
    rest = body[start:]
    return FakeResponse(
        206,
        rest,
        {
            "Content-Length": str(len(rest)),
            "Content-Range": f"bytes {start}-{len(body) - 1}/{len(body)}",
        },
    )


@pytest.fixture
def session():
    return ModisSession(token="test-token")


def download(session, tmp_path: Path, responses, **kwargs):
    with patch.object(session.session, "get", side_effect=responses) as get:
        paths = GranuleHandler.download_from_urls(
            [URL], session, path=str(tmp_path), backoff=0, **kwargs
        )
    return paths, get


class TestDownloadFromUrls:
    def test_writes_the_file_and_leaves_no_part_file(self, session, tmp_path):
        paths, _ = download(session, tmp_path, [FakeResponse()])

        assert paths == [tmp_path / "X.h5"]
        assert paths[0].read_bytes() == CONTENT
        assert not (tmp_path / "X.h5.part").exists()

    def test_resumes_a_short_read_with_a_range_request(self, session, tmp_path):
        responses = [FakeResponse(fail_after=4), partial(4)]

        paths, get = download(session, tmp_path, responses)

        assert paths[0].read_bytes() == CONTENT
        assert get.call_args_list[1].kwargs["headers"]["Range"] == "bytes=4-"

    def test_restarts_when_the_server_ignores_the_range(self, session, tmp_path):
        responses = [FakeResponse(fail_after=4), FakeResponse()]

        paths, _ = download(session, tmp_path, responses)

        assert paths[0].read_bytes() == CONTENT

    def test_retries_when_fewer_bytes_arrive_than_announced(self, session, tmp_path):
        truncated = FakeResponse(body=CONTENT[:6], headers={"Content-Length": "10"})

        paths, _ = download(session, tmp_path, [truncated, partial(6)])

        assert paths[0].read_bytes() == CONTENT

    def test_retries_a_server_error(self, session, tmp_path):
        paths, _ = download(session, tmp_path, [FakeResponse(503), FakeResponse()])

        assert paths[0].read_bytes() == CONTENT

    def test_does_not_retry_unauthorized(self, session, tmp_path):
        with patch.object(
            session.session, "get", side_effect=[FakeResponse(401), FakeResponse()]
        ) as get, pytest.raises(requests.HTTPError):
            GranuleHandler.download_from_urls(
                [URL], session, path=str(tmp_path), backoff=0
            )

        assert get.call_count == 1
        assert not (tmp_path / "X.h5").exists()

    def test_gives_up_after_the_retries_and_keeps_no_final_file(
        self, session, tmp_path
    ):
        truncated = [
            FakeResponse(body=CONTENT[:6], headers={"Content-Length": "10"})
            for _ in range(3)
        ]

        with pytest.raises(IncompleteDownloadError):
            download(session, tmp_path, truncated, retries=2)

        assert not (tmp_path / "X.h5").exists()

    def test_restarts_when_the_range_is_not_satisfiable(self, session, tmp_path):
        (tmp_path / "X.h5.part").write_bytes(b"stale bytes beyond the end")

        paths, _ = download(session, tmp_path, [FakeResponse(416), FakeResponse()])

        assert paths[0].read_bytes() == CONTENT

    def test_keeps_an_existing_complete_file(self, session, tmp_path):
        existing = tmp_path / "X.h5"
        existing.write_bytes(b"9876543210")

        download(session, tmp_path, [FakeResponse()])

        assert existing.read_bytes() == b"9876543210"

    def test_force_replaces_an_existing_file(self, session, tmp_path):
        existing = tmp_path / "X.h5"
        existing.write_bytes(b"9876543210")

        download(session, tmp_path, [FakeResponse()], force=True)

        assert existing.read_bytes() == CONTENT

    def test_passes_a_timeout_to_every_request(self, session, tmp_path):
        _, get = download(session, tmp_path, [FakeResponse()], timeout=(1, 2))

        assert get.call_args.kwargs["timeout"] == (1, 2)

    def test_asks_for_unencoded_bytes(self, session, tmp_path):
        _, get = download(session, tmp_path, [FakeResponse()])

        assert get.call_args.kwargs["headers"]["Accept-Encoding"] == "identity"

    @pytest.mark.parametrize(
        "response",
        [
            FakeResponse(
                body=b"<html>Earthdata Login</html>",
                headers={"Content-Length": "28", "Content-Type": "text/html"},
            ),
            FakeResponse(url="https://urs.earthdata.nasa.gov/oauth/authorize"),
        ],
        ids=["html", "login-host"],
    )
    def test_raises_on_the_login_page_without_retrying(
        self, session, tmp_path, response
    ):
        with patch.object(
            session.session, "get", side_effect=[response, FakeResponse()]
        ) as get, pytest.raises(EarthdataLoginError):
            GranuleHandler.download_from_urls(
                [URL], session, path=str(tmp_path), backoff=0
            )

        assert get.call_count == 1
        assert not (tmp_path / "X.h5").exists()
        assert not (tmp_path / "X.h5.part").exists()

    def test_backoff_is_capped(self, session, tmp_path):
        responses = [FakeResponse(503) for _ in range(6)] + [FakeResponse()]

        with patch.object(session.session, "get", side_effect=responses), patch(
            "modis_tools.granule_handler.time.sleep"
        ) as sleep:
            GranuleHandler.download_from_urls(
                [URL], session, path=str(tmp_path), backoff=10, retries=6
            )

        delays = [c.args[0] for c in sleep.call_args_list]
        assert delays == [10, 20, 40, 60, 60, 60]

    def test_still_rejects_an_empty_body(self, session, tmp_path):
        empty = FakeResponse(body=b"", headers={"Content-Length": "0"})

        with pytest.raises(FileNotFoundError):
            download(session, tmp_path, [empty])


class TestTokenRequests:
    def test_token_session_requests_the_data_url_directly(self, session, tmp_path):
        with patch.object(GranuleHandler, "_get_location") as get_location:
            _, get = download(session, tmp_path, [FakeResponse()])

        get_location.assert_not_called()
        assert get.call_args.args[0] == URL
