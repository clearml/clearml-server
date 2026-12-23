"""
Black-box contract tests of the fileserver (fileserver/fileserver.py), driven over
HTTP with an apiserver session token.

They pin what the SDK (clearml StorageHelper), the webapp and the server-side delete
jobs rely on: status codes, response bodies and headers (Content-Length, Range,
conditional requests, Content-Disposition), authentication and deletion semantics,
including the paths of delete_many that resolve to the upload folder itself, such as
".", "./", "a/.." or "%2E": they are rejected with "Empty path not allowed".

Requires a running fileserver on hosts.fileserver (default http://localhost:8081) that
validates tokens against the apiserver these tests log in to. The tests are skipped
when the fileserver is not reachable. The /delete_many tests are skipped when the
fileserver does not register the endpoint (fileserver.delete.allow_batch is off).

All the files are uploaded under fs-tests/<random id>/ and deleted after each test.
The delete_many tests of paths that resolve to the upload folder are skipped unless
CLEARML_TEST_DESTRUCTIVE=1 is set. Set it against a disposable server only.

The test of a logged-out token that the fileserver has cached waits for its cache entry
to expire, so it is skipped unless CLEARML_TEST_FILESERVER_TOKENS_CACHE_SEC is set to the
fileserver.auth.tokens_cache_threshold_sec of the tested fileserver.

Run: pytest apiserver/tests/automated/test_fileserver.py
"""

import os
import time
import uuid
from typing import Mapping, Optional, Sequence
from unittest import SkipTest
from urllib.parse import quote

import requests

from apiserver.config_repo import config
from apiserver.tests.api_client import APIClient
from apiserver.tests.automated import TestService

fileserver_url = config.get("hosts.fileserver").rstrip("/")
request_timeout_sec = 30
# opt-in for the tests that address the upload folder itself
destructive_tests = os.environ.get("CLEARML_TEST_DESTRUCTIVE") == "1"
# fileserver.auth.tokens_cache_threshold_sec of the tested fileserver, when it is short
# enough to wait for a cached token of a logged-out session to be refused
tokens_cache_sec = int(os.environ.get("CLEARML_TEST_FILESERVER_TOKENS_CACHE_SEC") or 0)

# 1 KB of known bytes, so that ranges can be checked against slices
test_data = bytes(range(256)) * 4


class FileserverTestBase(TestService):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # the fileserver has no healthcheck endpoint, an unauthenticated ping is open
        try:
            requests.get(f"{fileserver_url}/", timeout=5)
        except requests.RequestException:
            raise SkipTest(f"Fileserver is not running at {fileserver_url}")

    def setUp(self, **kwargs):
        super().setUp(**kwargs)
        self.root = f"fs-tests/{uuid.uuid4().hex}"
        self.uploaded = set()
        self.defer(self._delete_uploaded, can_fail=True)

    @staticmethod
    def _auth_headers(client: APIClient, headers: Optional[dict] = None) -> dict:
        return {"Authorization": f"Bearer {client.session_token}", **(headers or {})}

    def _upload(
        self,
        files: Mapping[str, bytes],
        client: APIClient = None,
        headers: dict = None,
    ) -> requests.Response:
        """Upload the way the SDK does: one multipart field per file, named by its path"""
        res = requests.post(
            f"{fileserver_url}/",
            files={path: (path, data) for path, data in files.items()},
            headers=self._auth_headers(client or self.api, headers),
            timeout=request_timeout_sec,
        )
        if res.status_code == 200:
            self.uploaded.update(res.json())
        return res

    def _request(
        self,
        method: str,
        path: str,
        client: APIClient = None,
        headers: dict = None,
        params: dict = None,
        quoted: bool = True,
    ) -> requests.Response:
        """
        Identity encoding keeps flask-compress from gzipping text responses,
        so that bodies and Content-Length can be compared as stored
        """
        return requests.request(
            method,
            f"{fileserver_url}/{quote(path) if quoted else path}",
            headers=self._auth_headers(
                client or self.api, {"Accept-Encoding": "identity", **(headers or {})}
            ),
            params=params,
            timeout=request_timeout_sec,
        )

    def _get(self, path: str, **kwargs) -> requests.Response:
        return self._request("GET", path, **kwargs)

    def _delete_uploaded(self):
        # removes the test folder with the files, when the batch delete is available
        res = requests.post(
            f"{fileserver_url}/delete_many",
            json={"files": [self.root]},
            headers=self._auth_headers(self.api),
            timeout=request_timeout_sec,
        )
        if res.status_code == 200:
            return
        for path in self.uploaded:
            self._request("DELETE", path)

    def _delete_many(self, paths: Sequence[str]) -> dict:
        res = requests.post(
            f"{fileserver_url}/delete_many",
            json={"files": paths},
            headers=self._auth_headers(self.api),
            timeout=request_timeout_sec,
        )
        if res.status_code in (404, 405):
            self.skipTest("The fileserver runs without fileserver.delete.allow_batch")
        self.assertEqual(res.status_code, 200)
        return res.json()

    def _require_destructive_tests(self):
        if not destructive_tests:
            self.skipTest(
                "Addresses the upload folder itself. Set CLEARML_TEST_DESTRUCTIVE=1 "
                "to run it against a disposable server"
            )

    def _upload_ok(self, path: str, data: bytes = test_data, client: APIClient = None):
        res = self._upload({path: data}, client=client)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [path])

    def _assert_stored(self, *paths: str, data: bytes = test_data):
        for path in paths:
            res = self._get(path)
            self.assertEqual(res.status_code, 200, path)
            self.assertEqual(res.content, data, path)


class TestFileserver(FileserverTestBase):
    def test_ping(self):
        res = requests.get(f"{fileserver_url}/", timeout=request_timeout_sec)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.text, "OK")

        # a token, when sent, is validated
        res = requests.get(
            f"{fileserver_url}/",
            headers=self._auth_headers(self.api),
            timeout=request_timeout_sec,
        )
        self.assertEqual(res.status_code, 200)

        res = requests.get(
            f"{fileserver_url}/",
            headers={"Authorization": "Bearer not-a-token"},
            timeout=request_timeout_sec,
        )
        self.assertEqual(res.status_code, 401)

    def test_auth_required(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        url = f"{fileserver_url}/{path}"

        res = requests.post(
            f"{fileserver_url}/",
            files={f"{self.root}/new.bin": (path, test_data)},
            timeout=request_timeout_sec,
        )
        self.assertEqual(res.status_code, 401)

        for authorization in ("Bearer not-a-token", "Basic dXNlcjpwYXNz"):
            res = requests.get(
                url,
                headers={"Authorization": authorization},
                timeout=request_timeout_sec,
            )
            self.assertEqual(res.status_code, 401, authorization)

        for method in ("GET", "HEAD", "DELETE"):
            res = requests.request(method, url, timeout=request_timeout_sec)
            self.assertEqual(res.status_code, 401, method)

        res = requests.post(
            f"{fileserver_url}/delete_many",
            json={"files": [path]},
            timeout=request_timeout_sec,
        )
        self.assertIn(res.status_code, (401, 404, 405))

        self._assert_stored(path)
        self.assertEqual(self._get(f"{self.root}/new.bin").status_code, 404)

    def test_cookie_auth(self):
        """
        The webapp loads fileserver URLs in <img> and <video> tags and anchors, authenticated
        by cookie. Uses the default cookie name (fileserver.auth.cookie_names)
        """
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        res = requests.get(
            f"{fileserver_url}/{path}",
            cookies={"clearml_token_basic": self.api.session_token},
            timeout=request_timeout_sec,
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, test_data)

    def test_upload_download(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)

        res = self._get(path)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, test_data)
        self.assertEqual(res.headers["Content-Length"], str(len(test_data)))
        self.assertEqual(res.headers["Accept-Ranges"], "bytes")
        self.assertEqual(
            res.headers["Content-Disposition"], "inline; filename=data.bin"
        )

        # unknown query args, such as the webapp cache buster, do not change the response
        res = self._get(path, params={"X-Amz-Date": "1790000000000"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.content, test_data)

    def test_special_characters(self):
        """
        The SDK uploads with the raw name as the multipart field name and stores the
        URL with its path quote()d; downloads and deletes use that stored form, and the
        fileserver decodes it exactly once
        """
        names = (
            "with space.bin",
            "percent%20literal.bin",
            "plus+sign.bin",
            "hash#and?query.bin",
            "amp&eq=semi;colon:comma,at@.bin",
            "apostrophe'brackets[](){}.bin",
            "tilde~caret^pipe|dollar$bang!.bin",
            "кириллица.bin",
            "日本語.bin",
            "emoji😀.bin",
        )
        for name in names:
            with self.subTest(name=name):
                path = f"{self.root}/dir with space/{name}"
                self._upload_ok(path)

                res = self._get(path)
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.content, test_data)
                self.assertEqual(self._request("HEAD", path).status_code, 200)

                res = self._request("DELETE", path)
                self.assertEqual(res.status_code, 200)
                self.assertEqual(res.json(), path)
                self.assertEqual(self._get(path).status_code, 404)

        # a literal "%20" in a name is a different file than a space
        self._upload_ok(f"{self.root}/a%20b.bin", data=b"percent")
        self._upload_ok(f"{self.root}/a b.bin", data=b"space")
        self.assertEqual(self._get(f"{self.root}/a%20b.bin").content, b"percent")
        self.assertEqual(self._get(f"{self.root}/a b.bin").content, b"space")

    def test_large_file(self):
        """Large enough to be spooled to disk on upload and streamed on download"""
        size = 16 * 1024 * 1024
        data = test_data * (size // len(test_data))
        path = f"{self.root}/large.bin"
        self._upload_ok(path, data=data)

        res = self._get(path)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["Content-Length"], str(size))
        self.assertEqual(res.content, data)

        # a seek into the middle, as a <video> element does
        start, end = size // 2, size // 2 + 1024 * 1024 - 1
        res = self._get(path, headers={"Range": f"bytes={start}-{end}"})
        self.assertEqual(res.status_code, 206)
        self.assertEqual(res.headers["Content-Range"], f"bytes {start}-{end}/{size}")
        self.assertEqual(res.content, data[start : end + 1])

    def test_upload_several_files(self):
        files = {f"{self.root}/one.bin": b"one", f"{self.root}/sub/two.bin": b"two"}
        res = self._upload(files)
        self.assertEqual(res.status_code, 200)
        self.assertEqualNoOrder(res.json(), list(files))
        for path, data in files.items():
            self.assertEqual(self._get(path).content, data)

    def test_upload_overwrite(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        self._upload_ok(path, data=b"new content")
        res = self._get(path)
        self.assertEqual(res.content, b"new content")
        self.assertEqual(res.headers["Content-Length"], str(len(b"new content")))

    def test_upload_invalid_names(self):
        # a name that leads out of the upload folder fails the request
        res = self._upload({"../escape.bin": test_data})
        self.assertEqual(res.status_code, 404)

        # a leading slash is stripped rather than rejected
        res = self._upload({f"/{self.root}/leading.bin": test_data})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), [f"{self.root}/leading.bin"])
        self._assert_stored(f"{self.root}/leading.bin")

    def test_upload_content_encoding_rejected(self):
        path = f"{self.root}/data.bin"
        res = self._upload({path: test_data}, headers={"Content-Encoding": "gzip"})
        self.assertEqual(res.status_code, 415)
        self.assertEqual(self._get(path).status_code, 404)

    def test_download_missing(self):
        for method in ("GET", "HEAD"):
            res = self._request(method, f"{self.root}/missing.bin")
            self.assertEqual(res.status_code, 404, method)

    def test_content_disposition(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        res = self._get(path, params={"download": ""})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.headers["Content-Disposition"], "attachment; filename=data.bin"
        )
        self.assertEqual(res.content, test_data)

        name = "данные.bin"
        self._upload_ok(f"{self.root}/{name}")
        res = self._get(f"{self.root}/{name}")
        self.assertEqual(res.status_code, 200)
        disposition = res.headers["Content-Disposition"]
        self.assertTrue(disposition.startswith("inline;"), disposition)
        self.assertIn(f"filename*=UTF-8''{quote(name)}", disposition)

    def test_content_type(self):
        self._upload_ok(f"{self.root}/image.png")
        res = self._get(f"{self.root}/image.png")
        self.assertEqual(res.headers["Content-Type"], "image/png")

        # gzipped files are served as opaque bytes, not as a gzip-encoded response
        self._upload_ok(f"{self.root}/metrics.json.gz")
        res = self._get(f"{self.root}/metrics.json.gz")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["Content-Type"], "application/octet-stream")
        self.assertNotIn("Content-Encoding", res.headers)
        self.assertEqual(res.content, test_data)

    def test_range(self):
        path = f"{self.root}/video.bin"
        self._upload_ok(path)
        size = len(test_data)

        res = self._get(path, headers={"Range": "bytes=0-9"})
        self.assertEqual(res.status_code, 206)
        self.assertEqual(res.headers["Content-Range"], f"bytes 0-9/{size}")
        self.assertEqual(res.headers["Content-Length"], "10")
        self.assertEqual(res.content, test_data[:10])

        res = self._get(path, headers={"Range": "bytes=-5"})
        self.assertEqual(res.status_code, 206)
        self.assertEqual(res.content, test_data[-5:])

        res = self._get(path, headers={"Range": f"bytes={size * 2}-{size * 3}"})
        self.assertEqual(res.status_code, 416)

    def test_conditional(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        res = self._get(path)
        etag = res.headers["ETag"]
        last_modified = res.headers["Last-Modified"]

        res = self._get(path, headers={"If-None-Match": etag})
        self.assertEqual(res.status_code, 304)

        res = self._get(path, headers={"If-Modified-Since": last_modified})
        self.assertEqual(res.status_code, 304)

    def test_head(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        res = self._request("HEAD", path)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.headers["Content-Length"], str(len(test_data)))
        self.assertEqual(res.content, b"")


class TestFileserverTokens(FileserverTestBase):
    """
    The fileserver caches the tokens it validated. A cached token must not stay
    accepted after it expires, and after logout only until its cache entry expires
    """

    def _token_client(self, expiration_sec: int = None) -> APIClient:
        token = self.api.auth.login(expiration_sec=expiration_sec).token
        return APIClient(base_url=self.api.base_url, session_token=token)

    def _wait_for_status(
        self, path: str, client: APIClient, status: int, timeout_sec: float
    ) -> int:
        deadline = time.monotonic() + timeout_sec
        while True:
            res_status = self._get(path, client=client).status_code
            if res_status == status or time.monotonic() > deadline:
                return res_status
            time.sleep(1)

    def test_expired_token(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        expiration_sec = 5
        client = self._token_client(expiration_sec=expiration_sec)
        expires_at = time.monotonic() + expiration_sec

        # validated by the apiserver and cached by the fileserver
        for _ in range(2):
            res = self._get(path, client=client)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.content, test_data)

        time.sleep(max(0.0, expires_at - time.monotonic()) + 2)
        for method in ("GET", "HEAD", "DELETE"):
            res = self._request(method, path, client=client)
            self.assertEqual(res.status_code, 401, method)
        res = self._upload({f"{self.root}/new.bin": test_data}, client=client)
        self.assertEqual(res.status_code, 401)
        self._assert_stored(path)

    def test_logged_out_token_not_cached(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        client = self._token_client()
        client.auth.logout()
        self.assertEqual(self._get(path, client=client).status_code, 401)

    def test_logged_out_token_cached(self):
        if not tokens_cache_sec:
            self.skipTest(
                "Set CLEARML_TEST_FILESERVER_TOKENS_CACHE_SEC to the "
                "fileserver.auth.tokens_cache_threshold_sec of the tested fileserver"
            )
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        client = self._token_client()
        self.assertEqual(self._get(path, client=client).status_code, 200)

        client.auth.logout()
        self.assertEqual(
            self._wait_for_status(
                path, client=client, status=401, timeout_sec=tokens_cache_sec + 5
            ),
            401,
        )
        self._assert_stored(path)


class TestFileserverDelete(FileserverTestBase):
    def test_delete(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)

        res = self._request("DELETE", path)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), path)
        self.assertEqual(self._get(path).status_code, 404)

        res = self._request("DELETE", path)
        self.assertEqual(res.status_code, 404)

    def test_delete_folder_not_allowed(self):
        """The single DELETE removes regular files only"""
        path = f"{self.root}/folder/data.bin"
        self._upload_ok(path)
        res = self._request("DELETE", f"{self.root}/folder")
        self.assertEqual(res.status_code, 404)
        self._assert_stored(path)

    def test_delete_root_not_allowed(self):
        """
        Paths that resolve to the upload folder itself. Sent percent-encoded as they
        are, since the HTTP client drops the literal "." and ".." segments
        """
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        for url_path in ("%2E%2F", "a%2F..", f"{quote(self.root)}%2F..%2F.."):
            with self.subTest(path=url_path):
                res = self._request("DELETE", url_path, quoted=False)
                self.assertEqual(res.status_code, 404)
        self._assert_stored(path)

    def test_delete_many(self):
        folder = f"{self.root}/folder"
        file = f"{self.root}/file.bin"
        kept = f"{self.root}/kept.bin"
        for path in (f"{folder}/one.bin", f"{folder}/sub/two.bin", file, kept):
            self._upload_ok(path)

        res = self._delete_many([folder, file])
        self.assertEqual(res, {"deleted": {folder: folder, file: file}, "errors": {}})
        for path in (f"{folder}/one.bin", f"{folder}/sub/two.bin", file):
            self.assertEqual(self._get(path).status_code, 404, path)
        self._assert_stored(kept)

    def test_delete_many_percent_encoded_paths(self):
        """
        The server-side delete jobs send paths percent-encoded, as parsed from the
        stored URLs, and match the results by the exact strings they sent
        """
        paths = [
            f"{self.root}/with space.bin",
            f"{self.root}/plus+sign.bin",
            f"{self.root}/percent%20literal.bin",
            f"{self.root}/кириллица.bin",
        ]
        for path in paths:
            self._upload_ok(path)
        encoded = [quote(path) for path in paths]

        res = self._delete_many(encoded)
        self.assertEqual(res, {"deleted": dict(zip(encoded, paths)), "errors": {}})
        for path in paths:
            self.assertEqual(self._get(path).status_code, 404, path)

    def test_delete_many_sibling_prefix(self):
        self._upload_ok(f"{self.root}/abc/one.bin")
        self._upload_ok(f"{self.root}/abcdef/two.bin")

        res = self._delete_many([f"{self.root}/abc"])
        self.assertEqual(res["errors"], {})
        self.assertEqual(self._get(f"{self.root}/abc/one.bin").status_code, 404)
        # a folder whose name only starts with the deleted one is untouched
        self._assert_stored(f"{self.root}/abcdef/two.bin")

    def test_delete_many_errors(self):
        path = f"{self.root}/data.bin"
        self._upload_ok(path)
        missing = f"{self.root}/missing.bin"
        res = self._delete_many(["", "/", missing])
        self.assertEqual(
            res,
            {
                "deleted": {},
                "errors": {
                    "Empty path not allowed": ["", "/"],
                    "Not found": [missing],
                },
            },
        )
        self._assert_stored(path)

    def test_delete_many_root_not_allowed(self):
        """
        Paths that resolve to the upload folder itself, also percent-encoded,
        are rejected and nothing is deleted
        """
        self._require_destructive_tests()
        stored = (f"{self.root}/a/b/one.bin", f"{self.root}/two.bin")
        for path in stored:
            self._upload_ok(path)

        paths = (
            ".",
            "./",
            "a/..",
            "%2E",
            "a%2F..",
            f"{self.root}/../..",
            f"{quote(self.root)}%2F..%2F..",
        )
        for path in paths:
            with self.subTest(path=path):
                res = self._delete_many([path])
                self.assertEqual(
                    res, {"deleted": {}, "errors": {"Empty path not allowed": [path]}}
                )
                self._assert_stored(*stored)

    def test_delete_many_root_with_other_paths(self):
        self._require_destructive_tests()
        deleted = f"{self.root}/a/one.bin"
        kept = f"{self.root}/two.bin"
        for path in (deleted, kept):
            self._upload_ok(path)

        res = self._delete_many([".", deleted])
        self.assertEqual(
            res,
            {
                "deleted": {deleted: deleted},
                "errors": {"Empty path not allowed": ["."]},
            },
        )
        self.assertEqual(self._get(deleted).status_code, 404)
        self._assert_stored(kept)

    def test_delete_many_outside_of_store(self):
        path = f"{self.root}/a/one.bin"
        self._upload_ok(path)
        for outside in ("..", "../x", f"{self.root}/../../.."):
            with self.subTest(path=outside):
                res = self._delete_many([outside])
                self.assertEqual(
                    res, {"deleted": {}, "errors": {"Not found": [outside]}}
                )
                self._assert_stored(path)
