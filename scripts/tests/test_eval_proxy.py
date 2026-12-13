"""eval_proxy の呼び出し元制限のテスト。

proxy は標準ライブラリのみで動かす方針なので、テストも unittest で書く。
claude CLI は呼ばない（subprocess.run を差し替える）。

    python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import eval_proxy


class _Completed:
    returncode = 0
    stdout = "generated"
    stderr = ""


class ProxyServerTestCase(unittest.TestCase):
    token = ""

    def setUp(self) -> None:
        patcher = mock.patch.object(eval_proxy, "PROXY_TOKEN", self.token)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), eval_proxy.ProxyHandler)
        self.port = self.server.server_address[1]
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        *,
        host: str = "localhost",
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        payload = json.dumps(body).encode() if body is not None else None
        sent = {"Host": host, **(headers or {})}
        if payload is not None:
            sent["Content-Type"] = content_type
        conn.request(method, path, body=payload, headers=sent)
        resp = conn.getresponse()
        data = json.loads(resp.read() or b"{}")
        result = resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        conn.close()
        return result


class BrowserOriginTests(ProxyServerTestCase):
    def test_health_from_localhost(self) -> None:
        status, _, data = self.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"status": "ok"})

    def test_docker_host_header_is_allowed(self) -> None:
        status, _, _ = self.request("POST", "/path-exists", {"path": "/"}, host="host.docker.internal:19001")
        self.assertEqual(status, 200)

    def test_rebinding_host_header_is_rejected(self) -> None:
        status, _, _ = self.request("POST", "/path-exists", {"path": "/"}, host="attacker.example:19001")
        self.assertEqual(status, 403)

    def test_text_plain_simple_request_is_rejected(self) -> None:
        status, _, _ = self.request("POST", "/path-exists", {"path": "/"}, content_type="text/plain")
        self.assertEqual(status, 415)

    def test_no_cors_header(self) -> None:
        _, headers, _ = self.request("GET", "/health")
        self.assertNotIn("access-control-allow-origin", headers)

    def test_non_object_json_is_rejected(self) -> None:
        status, _, _ = self.request("POST", "/path-exists", [1, 2])
        self.assertEqual(status, 400)

    def test_oversized_body_is_rejected(self) -> None:
        with mock.patch.object(eval_proxy, "MAX_BODY_BYTES", 10):
            status, _, _ = self.request("POST", "/path-exists", {"path": "/" * 20})
        self.assertEqual(status, 413)


class ContentLengthTests(ProxyServerTestCase):
    """応答に Content-Length が付き、本文のバイト長と一致すること。

    HTTP/1.0 応答で Content-Length が無いと、受け手は接続が閉じるまでを本文と
    みなすしかなく、Docker の host.docker.internal 経由で生成文が途中で切れた。
    """

    def _raw_request(self, path: str, body: dict) -> tuple[int, str | None, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(
            "POST",
            path,
            body=json.dumps(body).encode(),
            headers={"Host": "localhost", "Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read()
        result = resp.status, resp.getheader("Content-Length"), raw
        conn.close()
        return result

    def test_multibyte_generated_text_has_exact_content_length(self) -> None:
        completed = _Completed()
        completed.stdout = "志望の動機" * 200
        with mock.patch.object(eval_proxy.subprocess, "run", return_value=completed):
            status, length, raw = self._raw_request("/evaluate", {"prompt": "p"})
        self.assertEqual(status, 200)
        self.assertIsNotNone(length)
        self.assertEqual(int(length or 0), len(raw))
        self.assertEqual(json.loads(raw)["text"], "志望の動機" * 200)

    def test_error_response_has_content_length(self) -> None:
        status, length, raw = self._raw_request("/evaluate", {})
        self.assertEqual(status, 400)
        self.assertEqual(int(length or 0), len(raw))


class TokenTests(ProxyServerTestCase):
    token = "test-token"

    def test_missing_token_is_rejected(self) -> None:
        status, _, _ = self.request("POST", "/path-exists", {"path": "/"})
        self.assertEqual(status, 401)

    def test_wrong_token_is_rejected(self) -> None:
        status, _, _ = self.request(
            "POST", "/path-exists", {"path": "/"}, headers={eval_proxy.TOKEN_HEADER: "wrong"}
        )
        self.assertEqual(status, 401)

    def test_correct_token_is_accepted(self) -> None:
        status, _, data = self.request(
            "POST", "/path-exists", {"path": "/"}, headers={eval_proxy.TOKEN_HEADER: self.token}
        )
        self.assertEqual(status, 200)
        self.assertEqual(data, {"exists": True})

    def test_health_does_not_require_token(self) -> None:
        status, _, _ = self.request("GET", "/health")
        self.assertEqual(status, 200)


class FindSkillsRootTests(unittest.TestCase):
    """作業ディレクトリをスキル実体のある祖先へ解決する。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.parent = self.root / "monorepo"
        self.child = self.parent / "service-a"
        self.child.mkdir(parents=True)
        (self.parent / ".claude" / "skills" / "review").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_returns_nearest_ancestor_with_skills(self) -> None:
        self.assertEqual(eval_proxy.find_skills_root(self.child), str(self.parent))

    def test_follows_symlinked_skills_dir_to_parent(self) -> None:
        (self.child / ".claude").mkdir()
        (self.child / ".claude" / "skills").symlink_to(self.parent / ".claude" / "skills")
        self.assertEqual(eval_proxy.find_skills_root(self.child), str(self.parent))

    def test_follows_skill_entry_symlinks_to_parent(self) -> None:
        skills = self.child / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "review").symlink_to(self.parent / ".claude" / "skills" / "review")
        self.assertEqual(eval_proxy.find_skills_root(self.child), str(self.parent))

    def test_child_with_own_skills_stays(self) -> None:
        (self.child / ".claude" / "skills" / "own").mkdir(parents=True)
        self.assertEqual(eval_proxy.find_skills_root(self.child), str(self.child))

    def test_none_when_no_skills(self) -> None:
        other = self.root / "plain" / "repo"
        other.mkdir(parents=True)
        with mock.patch.object(eval_proxy.Path, "home", return_value=self.root):
            self.assertIsNone(eval_proxy.find_skills_root(other))


class PathExistsSkillsRootTests(ProxyServerTestCase):
    def test_skills_root_only_when_requested(self) -> None:
        with mock.patch.object(eval_proxy, "find_skills_root", return_value="/x") as finder:
            _, _, plain = self.request("POST", "/path-exists", {"path": "/"})
            _, _, wanted = self.request("POST", "/path-exists", {"path": "/", "want_skills_root": True})
        self.assertNotIn("skills_root", plain)
        self.assertEqual(wanted["skills_root"], "/x")
        finder.assert_called_once()


class AllowedToolsTests(unittest.TestCase):
    def _tools_for(self, allow_bash: bool) -> str:
        with mock.patch.object(eval_proxy, "ALLOW_BASH", allow_bash), mock.patch.object(
            eval_proxy.subprocess, "run", return_value=_Completed()
        ) as run:
            eval_proxy.call_claude("prompt", cwd="/tmp")
        cmd = run.call_args.args[0]
        return cmd[cmd.index("--allowedTools") + 1]

    def test_bash_is_disabled_by_default(self) -> None:
        self.assertNotIn("Bash", self._tools_for(allow_bash=False).split(","))

    def test_bash_is_added_when_opted_in(self) -> None:
        self.assertIn("Bash", self._tools_for(allow_bash=True).split(","))

    def test_no_tools_without_cwd(self) -> None:
        with mock.patch.object(eval_proxy.subprocess, "run", return_value=_Completed()) as run:
            eval_proxy.call_claude("prompt")
        self.assertNotIn("--allowedTools", run.call_args.args[0])


class LoadSettingsTests(unittest.TestCase):
    def test_reads_only_eval_proxy_keys_and_env_wins(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text(
                'MYSQL_PASSWORD=secret\nEVAL_PROXY_TOKEN="from-file"\nEVAL_PROXY_HOST=172.17.0.1\n',
                encoding="utf-8",
            )
            with mock.patch.dict(eval_proxy.os.environ, {"EVAL_PROXY_HOST": "127.0.0.1"}, clear=True):
                settings = eval_proxy.load_settings(env_file)
        self.assertEqual(settings, {"EVAL_PROXY_TOKEN": "from-file", "EVAL_PROXY_HOST": "127.0.0.1"})

    def test_missing_file_is_ok(self) -> None:
        with mock.patch.dict(eval_proxy.os.environ, {}, clear=True):
            self.assertEqual(eval_proxy.load_settings(Path("/nonexistent/.env")), {})


class HostNameTests(unittest.TestCase):
    def test_parses_host_variants(self) -> None:
        cases = {
            "localhost:19001": "localhost",
            "HOST.DOCKER.INTERNAL:19001": "host.docker.internal",
            "[::1]:19001": "::1",
            "127.0.0.1": "127.0.0.1",
        }
        for header, expected in cases.items():
            with self.subTest(header=header):
                self.assertEqual(eval_proxy._host_name(header), expected)


if __name__ == "__main__":
    unittest.main()
