"""claude の作業ディレクトリ解決を固定する。

登録されたリポジトリが、スキルや設定を親と共有する子リポジトリのことがある。
子を cwd にすると親起点の相対パスが解決できないので、スキル実体のある親を
eval-proxy に問い合わせて使う。解決できなければ元のパスのまま生成を続ける。
"""

from __future__ import annotations

from unittest.mock import patch

import httpx

from apps.core.services.evaluation_service import _work_dir, resolve_work_dir

CHILD = "/host/monorepo/service-a"
PARENT = "/host/monorepo"


def _resp(payload: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json=payload, request=httpx.Request("POST", "http://x"))


class TestResolveWorkDir:
    def test_親にスキル実体があれば親を返す(self) -> None:
        with patch("httpx.Client.post", return_value=_resp({"skills_root": PARENT})) as post:
            assert resolve_work_dir(CHILD) == PARENT
        assert post.call_args.kwargs["json"] == {"path": CHILD, "want_skills_root": True}

    def test_見つからなければ元のパスを使う(self) -> None:
        with patch("httpx.Client.post", return_value=_resp({"skills_root": None})):
            assert resolve_work_dir(CHILD) == CHILD

    def test_proxyが落ちていても元のパスにフォールバックする(self) -> None:
        # 解決できないことを理由に生成自体を止めない（従来動作を維持する）
        with patch("httpx.Client.post", side_effect=httpx.ConnectError("down")):
            assert resolve_work_dir(CHILD) == CHILD

    def test_古いproxyの応答でも落ちない(self) -> None:
        # want_skills_root を知らない proxy は exists だけを返す
        with patch("httpx.Client.post", return_value=_resp({"exists": True})):
            assert resolve_work_dir(CHILD) == CHILD


class TestWorkDirHelper:
    def test_リポジトリが無ければNone(self) -> None:
        assert _work_dir([]) is None

    def test_先頭のリポジトリを解決に使う(self) -> None:
        class _Repo:
            def __init__(self, path: str) -> None:
                self.local_path = path

        with patch(
            "apps.core.services.evaluation_service.resolve_work_dir",
            return_value=PARENT,
        ) as resolver:
            assert _work_dir([_Repo(CHILD), _Repo("/other")]) == PARENT  # type: ignore[list-item]
        resolver.assert_called_once_with(CHILD)
