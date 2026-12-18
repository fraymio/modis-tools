import logging
import os
import re
import time
from multiprocessing import cpu_count
from pathlib import Path
from typing import Any, Iterable, List, Optional, Tuple, Type, TypeVar, Union
from urllib.parse import urlsplit

import requests
from pydantic.networks import AnyUrl, HttpUrl
from requests.auth import HTTPProxyAuth
from requests.models import Response
from tqdm import tqdm
from tqdm.contrib.concurrent import process_map

from modis_tools.auth import ModisSession, has_download_cookies
from modis_tools.constants.urls import URLs
from modis_tools.models import Granule

logger = logging.getLogger(__name__)

T = TypeVar("T")
Timeout = Union[float, Tuple[float, float]]

DEFAULT_RETRIES = 5
DEFAULT_TIMEOUT_SECONDS: Tuple[float, float] = (30, 300)
DEFAULT_BACKOFF_SECONDS = 5.0
MAX_BACKOFF_SECONDS = 60.0
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
PART_SUFFIX = ".part"
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


class IncompleteDownloadError(IOError):
    """The bytes received do not match the size the server announced."""


class EarthdataLoginError(requests.HTTPError):
    """A download ended on the Earthdata Login page instead of the file,
    i.e. the credentials were not accepted. Retrying will not help."""


def _is_retryable(err: Exception) -> bool:
    if isinstance(err, requests.HTTPError):
        response = err.response
        return response is not None and response.status_code in RETRYABLE_STATUS_CODES
    return isinstance(
        err,
        (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
            IncompleteDownloadError,
        ),
    )


class GranuleHandler:
    @classmethod
    def download_from_granules(
        cls,
        one_or_many_granules: Union[Iterable[Granule], Granule],
        modis_session: ModisSession,
        ext: Union[str, Tuple] = ("hdf", "h5", "nc", "xml"),
        threads: int = 1,
        path: Optional[str] = None,
        force: bool = False,
        retries: int = DEFAULT_RETRIES,
        timeout: Timeout = DEFAULT_TIMEOUT_SECONDS,
        backoff: float = DEFAULT_BACKOFF_SECONDS,
    ) -> List[Path]:
        """Download the corresponding raster file for each item in `granules`

        Args:
            one_or_many_granules (Iterator[Granule]): Either a single `Granule`
                object, or Several `Granule` objects as an `Iterable` that have
                a `.link` property
            modis_session (ModisSession): A logged in `ModisSession` object
            ext (Union[str, Tuple]): Specify the permitted file extensions. If nothing is passed
                defaults to all of ("hdf", "h5", "nc", "xml").
            threads (int, optional): Specify how many concurrent processes or
                threads should be used while downloading. s an integer,
                specifying the maximum number of concurrently running workers.
                If 1 is given, no joblib parallelism is used at all, which is
                useful for debugging. If set to -1, all CPUs are used. For
                `threads` below -1, (n_cpus + 1 + n_jobs) are used. For example
                with `threads=-2`, all CPUs but one are used.
            path (Optional[str], optional): The directory to save the file. If set
                None, defaults to current directory.
            force (bool, optional): download file regardless if it exists and
                matches remote content size. Defaults to False.
            retries (int, optional): How many times to retry a file after a
                dropped connection, a timeout, a 429 or 5xx response, or a
                short read. Retries resume from the partial file when the
                server honours range requests.
            timeout (optional): Seconds to wait to connect and between chunks,
                as one number or a (connect, read) pair.
            backoff (float, optional): Seconds before the first retry,
                doubling each time up to 60. Defaults to 5.

        Returns:
            List[str]: Path to the newly downloaded file(s)
        """
        granules = cls._coerce_to_list(one_or_many_granules, Granule)
        urls = [cls.get_url_from_granule(x, ext) for x in granules]
        if threads in (None, 0, 1):
            return cls.download_from_urls(
                urls,
                modis_session=modis_session,
                path=path,
                force=force,
                disable=False,
                retries=retries,
                timeout=timeout,
                backoff=backoff,
            )
        n_threads = threads if threads > 1 else cpu_count() + 1 + threads
        result = process_map(
            cls.wrapper_download_from_urls,
            (
                (u, modis_session, path, force, True, retries, timeout, backoff)
                for u in urls
            ),
            max_workers=n_threads,
            total=len(urls),
            desc="Downloading",
            position=0,
            unit="file",
        )
        if isinstance(result[0], list):
            result = [item for sublist in result for item in sublist]
        return result

    @classmethod
    def wrapper_download_from_urls(cls, args: Iterable[Any]) -> List[Path]:
        """wrapper to unpack arguments for `download_from_urls`

        Args:
            args (Iterable[Any]): Iterator to unpack
        """
        return cls.download_from_urls(*args)

    @staticmethod
    def _coerce_to_list(
        possible_list: Union[Iterable[Any], Any], obj_type: Type[T]
    ) -> Iterable[T]:
        """Cast possible single object into list

        Args:
            possible_list (Union[Iterable[Any], Any]): Variable to be converted to a list
            obj_type (Type): The type of the item within the returned list.
                Even though `obj_type` isn't used in implementation, it's key in
                determining return type
        """
        if isinstance(possible_list, obj_type):
            possible_list = [possible_list]
        return possible_list

    @staticmethod
    def get_url_from_granule(granule: Granule, ext: Union[str, Tuple]) -> HttpUrl:
        """Return link for file extension from Earthdata resource."""
        for link in granule.links:
            if link.href.host in [
                URLs.RESOURCE.value,
                URLs.NSIDC_RESOURCE.value,
                URLs.MOD11A2_V061_RESOURCE.value,
                URLs.LAADS_RESOURCE.value,
                URLs.LAADS_CLOUD_RESOURCE.value,
                URLs.MODISA_L3b_CHL_V061_RESOURCE.value,
                URLs.MODISA_L3b_CHL_V061_RESOURCE_SCI.value,
            ] and link.href.path.endswith(ext):
                return link.href
        raise Exception("No matching link found")

    @classmethod
    def download_from_urls(
        cls,
        one_or_many_urls: Union[Iterable[HttpUrl], HttpUrl],
        modis_session: ModisSession,
        path: Optional[str] = None,
        force: bool = False,
        disable: bool = True,
        retries: int = DEFAULT_RETRIES,
        timeout: Timeout = DEFAULT_TIMEOUT_SECONDS,
        backoff: float = DEFAULT_BACKOFF_SECONDS,
    ) -> List[Path]:
        """Save file locally using remote name.

        Each file is written to `name`.part` and renamed once its size
        matches what the server announced, so a file at the final path is
        always complete.

        :param path directory to save file, defaults to current directory
        :type str or Path

        :param force download file regardless if it exists and matches remote
            content size
        :type bool, default False

        :param disable tqdm progress bar. Disable if using multiprocessing
        :type bool, default True

        :param retries retries per file after a transient failure
        :type int, default 5

        :param timeout seconds to connect and to wait between chunks
        :type float or (float, float), default (30, 300)

        :param backoff seconds before the first retry, doubling each time up
            to 60
        :type float, default 5

        :returns Path to the newly downloaded file
        :rtype List[Path]
        """
        urls = cls._coerce_to_list(one_or_many_urls, AnyUrl)
        file_paths = []
        for url in tqdm(urls, disable=disable, desc="Downloading", unit="file"):
            # In Pydantic v2, AnyUrl is no longer a string subclass,
            # so you can't use it directly with Path() or string operations.
            file_path = Path(path or "") / Path(str(url)).name
            cls._download_with_retries(
                url, modis_session, file_path, force, retries, timeout, backoff
            )
            file_paths.append(file_path)
        return file_paths

    @classmethod
    def _download_with_retries(
        cls,
        url: HttpUrl,
        modis_session: ModisSession,
        file_path: Path,
        force: bool,
        retries: int,
        timeout: Timeout,
        backoff: float,
    ) -> None:
        """Download `url` to `file_path`, retrying transient failures.

        Every attempt starts again from `url`, so expired redirect targets
        (cookies, presigned URLs) are fetched afresh.
        """
        part_path = file_path.with_name(file_path.name + PART_SUFFIX)
        if force:
            part_path.unlink(missing_ok=True)
        attempt = 0
        while True:
            try:
                cls._download_attempt(
                    url, modis_session, file_path, part_path, force, timeout
                )
                return
            except Exception as err:
                if not _is_retryable(err) or attempt >= retries:
                    raise
                attempt += 1
                delay = min(backoff * 2 ** (attempt - 1), MAX_BACKOFF_SECONDS)
                logger.warning(
                    "Download of %s failed (%s); retry %d of %d in %.0fs",
                    file_path.name,
                    err,
                    attempt,
                    retries,
                    delay,
                )
                time.sleep(delay)

    @classmethod
    def _download_attempt(
        cls,
        url: HttpUrl,
        modis_session: ModisSession,
        file_path: Path,
        part_path: Path,
        force: bool,
        timeout: Timeout,
    ) -> None:
        """One request: resume `part_path` if the server allows, else start over."""
        offset = part_path.stat().st_size if part_path.exists() else 0
        # Ask for the stored bytes: a decoded body would break both the size
        # check and the resume offset.
        headers = {"Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            req = cls._get(url, modis_session, headers=headers, timeout=timeout)
        except requests.HTTPError as err:
            if err.response is not None and err.response.status_code == 416:
                # The partial file is not a prefix of the remote file.
                part_path.unlink(missing_ok=True)
                raise IncompleteDownloadError(
                    f"Range not satisfiable for {file_path.name}; restarting"
                ) from err
            raise
        with req:
            resumed = offset > 0 and cls._range_start(req) == offset
            total = cls._total_size(req, offset if resumed else 0)
            if (
                not force
                and not offset
                and file_path.exists()
                and file_path.stat().st_size == total
            ):
                return
            if offset and not resumed:
                logger.info("Server ignored range for %s; restarting", file_path.name)
            with open(part_path, "ab" if resumed else "wb") as handle:
                for chunk in req.iter_content(chunk_size=2**20):
                    handle.write(chunk)
        received = part_path.stat().st_size
        if total >= 0 and received != total:
            raise IncompleteDownloadError(
                f"{file_path.name}: received {received} of {total} bytes"
            )
        os.replace(part_path, file_path)

    @staticmethod
    def _range_start(req: Response) -> Optional[int]:
        """First byte of a 206 response, or None for any other response."""
        if req.status_code != 206:
            return None
        match = _CONTENT_RANGE.fullmatch(req.headers.get("Content-Range", ""))
        return int(match.group(1)) if match else None

    @staticmethod
    def _total_size(req: Response, offset: int) -> int:
        """Size of the whole remote file in bytes, or -1 if unknown."""
        if req.status_code == 206:
            match = _CONTENT_RANGE.fullmatch(req.headers.get("Content-Range", ""))
            if match and match.group(3) != "*":
                return int(match.group(3))
        content_length = int(req.headers.get("Content-Length", -1))
        return offset + content_length if content_length >= 0 else -1

    @classmethod
    def _get(
        cls,
        url: HttpUrl,
        modis_session: ModisSession,
        stream: Optional[bool] = True,
        headers: Optional[dict] = None,
        timeout: Optional[Timeout] = DEFAULT_TIMEOUT_SECONDS,
    ) -> Response:
        """
        Get request for MODIS file url. Raise an error if no file content or
        if the response is an HTTP error.

        :param stream return content as chunked stream of data
        :type bool

        :param headers extra request headers, e.g. Range
        :type dict

        :param timeout seconds to connect and to wait between chunks
        :type float or (float, float)

        :rtype request
        """
        session = modis_session.session
        if modis_session.uses_token or has_download_cookies(session):
            # A token authenticates the data host directly; requests follows
            # its redirect and drops the token on the way to another host.
            location = url
        else:
            location = cls._get_location(url, modis_session, timeout=timeout)
        req = session.get(
            str(location), stream=stream, headers=headers, timeout=timeout
        )
        try:
            req.raise_for_status()
        except requests.HTTPError:
            req.close()
            raise
        if cls._is_login_page(req):
            req.close()
            raise EarthdataLoginError(
                f"Earthdata Login did not accept the credentials for {url}; "
                f"the download ended at {req.url}",
                response=req,
            )
        content_size = int(req.headers.get("Content-Length", -1))
        if req.status_code != 206 and content_size <= 1:
            req.close()
            raise FileNotFoundError("No file content found")
        return req

    @staticmethod
    def _is_login_page(req: Response) -> bool:
        """A rejected login can end as a 200 HTML page rather than a 401."""
        host = urlsplit(str(req.url or "")).hostname
        content_type = req.headers.get("Content-Type", "")
        return host == URLs.URS.value or content_type.startswith("text/html")

    @staticmethod
    def _get_location(
        url: HttpUrl,
        modis_session: ModisSession,
        timeout: Optional[Timeout] = DEFAULT_TIMEOUT_SECONDS,
    ) -> str:
        """Make initial request to fetch file location from header."""
        session = modis_session.session
        split_result = urlsplit(str(url))
        https_url = split_result._replace(scheme="https").geturl()
        if url.host == URLs.LAADS_RESOURCE.value:
            location_resp = session.get(
                https_url, allow_redirects=True, timeout=timeout
            )
            location = location_resp.url  # ends up being the same as https_url
        elif url.host == URLs.MODISA_L3b_CHL_V061_RESOURCE_SCI.value:
            location_resp = session.get(
                https_url, allow_redirects=True, timeout=timeout
            )
            # go to last re-direct location
            location = location_resp.history[-1].headers.get("Location")
        else:
            location_resp = session.get(
                https_url, allow_redirects=False, timeout=timeout
            )
            if location_resp.status_code == 401:
                # try using ProxyAuth if BasicAuth returns 401 (unauthorized)
                location_resp = session.get(
                    https_url,
                    allow_redirects=False,
                    auth=HTTPProxyAuth(modis_session.username, modis_session.password),
                    timeout=timeout,
                )
            location = location_resp.headers.get("Location")
        if not location:
            raise FileNotFoundError("No file location found")
        return location
