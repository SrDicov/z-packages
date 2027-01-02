"""
Unit tests for detector: void_update, rules, backends, engine.
"""

import tempfile
import unittest
from pathlib import Path

from core.adapter import RepoAdapter
from detector.engine import DetectionEngine
from detector.rules import RulesLoader
from detector.void_update import VoidUpdateParser


class TestDetector(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_void_update_parser(self):
        raw = """
site="https://example.com/releases"
pattern='href="pkg-\\K[\\d.]+(?=\\.tar\\.gz")'
ignore="alpha"
"""
        cfg = VoidUpdateParser.parse_string(raw)
        self.assertEqual(cfg.site, "https://example.com/releases")
        self.assertEqual(cfg.pattern, 'href="pkg-\\K[\\d.]+(?=\\.tar\\.gz")')
        self.assertEqual(cfg.ignore, "alpha")

    def test_rules_loader(self):
        yaml_content = """
exclude:
  - badpkg1
  - badpkg2

packages:
  mypkg:
    backend: "git_tags"
    url: "https://github.com/foo/mypkg.git"
"""
        rule_file = self.root / "rules.yml"
        rule_file.write_text(yaml_content)

        registry = RulesLoader.load_file(rule_file)
        self.assertTrue(registry.is_excluded("badpkg1"))
        self.assertFalse(registry.is_excluded("mypkg"))
        rule = registry.get_rule("mypkg")
        self.assertIsNotNone(rule)
        self.assertEqual(rule.backend, "git_tags")
        self.assertEqual(rule.url, "https://github.com/foo/mypkg.git")

    def test_rules_loader_nested_options(self):
        yaml_content = """
packages:
  mypkg:
    backend: "git_tags"
    url: "https://github.com/foo/mypkg.git"
    options:
      version_regex: "^v([0-9.]+)$"
      allow_prerelease: true
"""
        rule_file = self.root / "rules.yml"
        rule_file.write_text(yaml_content)

        registry = RulesLoader.load_file(rule_file)
        rule = registry.get_rule("mypkg")
        self.assertIsNotNone(rule)
        self.assertEqual(rule.options["version_regex"], "^v([0-9.]+)$")
        self.assertEqual(str(rule.options["allow_prerelease"]).lower(), "true")

    def test_repo_soar_rules_use_release_tags(self):
        rules_file = Path(__file__).resolve().parents[1] / "config" / "updates.rules.yml"
        registry = RulesLoader.load_file(rules_file)
        for pkg in ("soar", "soar-git"):
            rule = registry.get_rule(pkg)
            self.assertIsNotNone(rule, pkg)
            self.assertIn("^v(", rule.pattern, pkg)
            self.assertIn("^v(", rule.options.get("version_regex", ""), pkg)

    def test_git_tags_revision_suffix_is_not_part_of_version(self):
        from unittest import mock

        from detector.backends.git_tags import GitTagsBackend
        from detector.rules import PackageRule

        out = "aaa\trefs/tags/0.2.0_1\n"
        done = mock.Mock(returncode=0, stdout=out)
        rule = PackageRule(
            pkgname="iruka-xbps",
            backend="git_tags",
            url="https://example.test/iruka.git",
            pattern=r"^v?([0-9]+(?:\.[0-9]+)+)(?:_[0-9]+)?$",
            options={"version_regex": r"^v?([0-9]+(?:\.[0-9]+)+)(?:_[0-9]+)?$"},
        )
        with mock.patch("detector.backends.git_tags.subprocess.run", return_value=done):
            res = GitTagsBackend().detect_latest(None, rule)

        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "0.2.0")
        self.assertEqual(res.extra["tag"], "0.2.0_1")

    def test_detection_engine_version_comparison(self):
        self.assertTrue(DetectionEngine._is_newer_version("1.2.4", "1.2.3"))
        self.assertTrue(DetectionEngine._is_newer_version("2.0.0", "1.99.9"))
        self.assertFalse(DetectionEngine._is_newer_version("1.2.3", "1.2.3"))
        self.assertFalse(DetectionEngine._is_newer_version("1.2.2", "1.2.3"))

    def test_git_commits_backend(self):
        from unittest import mock

        from core.template import TemplateEditor
        from detector.backends.git_commits import GitCommitsBackend
        from detector.rules import PackageRule

        tmpl = TemplateEditor.parse_string(
            "pkgname=foo\nversion=1.0\nrevision=1\n_commit=aaaa\n"
            'distfiles="https://github.com/o/r/archive/${_commit}.tar.gz"\n'
        )
        rule = PackageRule(pkgname="foo", backend="git_commits", url="https://github.com/o/r")
        done = mock.Mock(returncode=0, stdout="b" * 40 + "\trefs/heads/main\n")
        with mock.patch("detector.backends.git_commits.subprocess.run", return_value=done):
            res = GitCommitsBackend().detect_latest(tmpl, rule)

        self.assertIsNotNone(res)
        self.assertEqual(res.extra["commit"], "b" * 40)
        self.assertEqual(res.extra["commit_var"], "_commit")

    def test_engine_commit_pin_comparison(self):
        from unittest import mock

        pkg = self.root / "srcpkgs" / "foo"
        pkg.mkdir(parents=True)
        (pkg / "template").write_text(
            "pkgname=foo\nversion=1.0\nrevision=1\n_commit=aaaa\n"
            'distfiles="https://github.com/o/r/archive/${_commit}.tar.gz"\n'
        )
        rule_file = self.root / "rules.yml"
        rule_file.write_text(
            "packages:\n  foo:\n    backend: git_commits\n    url: https://github.com/o/r\n"
        )
        engine = DetectionEngine(
            RepoAdapter(self.root), rules_path=rule_file, cache_dir=self.root / ".cache"
        )
        done = mock.Mock(returncode=0, stdout="bbbb\trefs/heads/main\n")
        with mock.patch("detector.backends.git_commits.subprocess.run", return_value=done):
            cand = engine.check_package("foo")

        self.assertIsNotNone(cand)
        self.assertTrue(cand.needs_update)
        self.assertEqual(cand.current_version, "aaaa")

    def test_github_repo_from_api_url(self):
        from detector.backends.github import GitHubBackend

        self.assertEqual(
            GitHubBackend._repo_from_url(
                "https://api.github.com/repos/Neko-Void-Linux/kernel-neko-void/releases/tags/latest"
            ),
            "Neko-Void-Linux/kernel-neko-void",
        )
        self.assertEqual(
            GitHubBackend._repo_from_url("https://github.com/owner/repo"), "owner/repo"
        )
        self.assertEqual(
            GitHubBackend._repo_from_url("https://github.com/owner/alert.git"), "owner/alert"
        )
        self.assertEqual(
            GitHubBackend._repo_from_url("https://github.com/owner/foo-git"), "owner/foo-git"
        )

    def test_codeberg_repo_slug_preserves_trailing_chars(self):
        from detector.backends.codeberg import CodebergBackend

        self.assertEqual(
            CodebergBackend._repo_slug_from_url("https://codeberg.org/owner/foo-git.git"),
            "owner/foo-git",
        )
        self.assertEqual(
            CodebergBackend._repo_slug_from_url("https://codeberg.org/api/v1/repos/owner/notes/releases"),
            "owner/notes",
        )

    def test_engine_gitcommit_short_sha_matches_prefix(self):
        from unittest import mock

        pkg = self.root / "srcpkgs" / "swaytiles"
        pkg.mkdir(parents=True)
        (pkg / "template").write_text(
            "pkgname=swaytiles\nversion=0.1.0\nrevision=2\n_gitcommit=160c2aa\n"
            'distfiles="https://github.com/sertacartun/swaytiles/archive/${_gitcommit}.tar.gz"\n'
        )
        rule_file = self.root / "rules.yml"
        rule_file.write_text(
            "packages:\n  swaytiles:\n    backend: git_commits\n    url: https://github.com/sertacartun/swaytiles.git\n"
        )
        engine = DetectionEngine(
            RepoAdapter(self.root), rules_path=rule_file, cache_dir=self.root / ".cache"
        )
        same = mock.Mock(returncode=0, stdout="160c2aa436933301bead3089d469ba669391f4c5\trefs/heads/main\n")
        with mock.patch("detector.backends.git_commits.subprocess.run", return_value=same):
            cand = engine.check_package("swaytiles")
        self.assertIsNotNone(cand)
        self.assertFalse(cand.needs_update)

        newer = mock.Mock(returncode=0, stdout="deadbeef1234567890abcdef1234567890abcdef\trefs/heads/main\n")
        with mock.patch("detector.backends.git_commits.subprocess.run", return_value=newer):
            cand = engine.check_package("swaytiles")
        self.assertIsNotNone(cand)
        self.assertTrue(cand.needs_update)

    def test_doctor_rule_mismatch_and_niri_settings_rule(self):
        from cli import check_rule_mismatch
        from core.template import TemplateEditor
        from detector.rules import PackageRule, RulesRegistry

        tmpl = TemplateEditor.parse_string(
            "pkgname=niri-settings\nversion=2026\nrevision=4\n"
            'distfiles="https://github.com/Neko-Void-Linux/niri-settings/releases/download/${version}/${pkgname}-${version}.tar.gz"\n'
        )
        bad = RulesRegistry(packages={"niri-settings": PackageRule("niri-settings", "git_tags")})
        self.assertIn("github_api", check_rule_mismatch("niri-settings", tmpl, bad))

        good = RulesRegistry(packages={"niri-settings": PackageRule("niri-settings", "github_api")})
        self.assertIsNone(check_rule_mismatch("niri-settings", tmpl, good))

        rules_file = Path(__file__).resolve().parents[1] / "config" / "updates.rules.yml"
        registry = RulesLoader.load_file(rules_file)
        self.assertEqual(registry.get_rule("niri-settings").backend, "github_api")
        self.assertEqual(registry.get_rule("opencode").backend, "github_api")
        self.assertEqual(registry.get_rule("swaytiles").backend, "git_commits")

    def test_github_backend_expands_pkgname_in_expected_asset(self):
        import json
        from unittest import mock
        from core.template import TemplateEditor
        from detector.backends.github import GitHubBackend
        from detector.rules import PackageRule

        tmpl = TemplateEditor.parse_string(
            "pkgname=niri-settings\nversion=2025\nrevision=1\n"
            'distfiles="https://github.com/Neko-Void-Linux/niri-settings/releases/download/${version}/${pkgname}-${version}.tar.gz"\n'
        )
        rule = PackageRule(
            pkgname="niri-settings",
            backend="github_api",
            url="https://github.com/Neko-Void-Linux/niri-settings",
            pattern=r"^([0-9]+(?:\.[0-9]+)*)$",
        )
        mock_rel = {
            "tag_name": "2026",
            "prerelease": False,
            "html_url": "https://github.com/Neko-Void-Linux/niri-settings/releases/tag/2026",
            "assets": [{"name": "niri-settings-2026.tar.gz"}],
        }
        mock_resp = mock.MagicMock()
        mock_resp.headers.get.return_value = None
        mock_resp.read.return_value = json.dumps(mock_rel).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        with mock.patch("urllib.request.urlopen", return_value=mock_resp):
            res = GitHubBackend().detect_latest(tmpl, rule)
        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "2026")

    def test_github_backend_expands_named_vars_in_expected_asset(self):
        import json
        from unittest import mock
        from core.template import TemplateEditor
        from detector.backends.github import GitHubBackend
        from detector.rules import PackageRule

        tmpl = TemplateEditor.parse_string(
            "pkgname=hydra-launcher\nversion=5.0.4\nrevision=1\n_hash=b6b6f07\n"
            'distfiles="https://github.com/hydralauncher/hydra/releases/download/v${version}/Hydra-Neo-${version}-${_hash}-amd64.deb"\n'
        )
        rule = PackageRule(
            pkgname="hydra-launcher",
            backend="github_api",
            url="https://github.com/hydralauncher/hydra",
            pattern=r"^Hydra-Neo-(?P<version>[0-9]+(?:\.[0-9]+)+)-(?P<_hash>[0-9a-f]+)-amd64\.deb$",
        )
        mock_rel = {
            "tag_name": "v5.0.5",
            "prerelease": False,
            "html_url": "https://github.com/hydralauncher/hydra/releases/tag/v5.0.5",
            "assets": [{"name": "Hydra-Neo-5.0.5-1234abc-amd64.deb"}],
        }
        mock_resp = mock.MagicMock()
        mock_resp.headers.get.return_value = None
        mock_resp.read.return_value = json.dumps(mock_rel).encode("utf-8")
        mock_resp.__enter__.return_value = mock_resp
        with mock.patch("urllib.request.urlopen", return_value=mock_resp):
            res = GitHubBackend().detect_latest(tmpl, rule)
        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "5.0.5")
        self.assertEqual(res.extra["named_vars"]["_hash"], "1234abc")

    def test_json_keys_backend(self):
        import json
        from unittest import mock

        from detector.backends.json_keys import JsonKeysBackend
        from detector.rules import PackageRule

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"master": {}, "0.13.0": {}, "0.9.0": {}}).encode()

        rule = PackageRule(pkgname="zig", backend="json-keys", url="https://example.test/index.json")
        with mock.patch(
            "detector.backends.json_keys.urllib.request.urlopen", return_value=FakeResp()
        ):
            res = JsonKeysBackend().detect_latest(None, rule)

        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "0.13.0")

    def test_git_tags_version_regex(self):
        from unittest import mock

        from detector.backends.git_tags import GitTagsBackend
        from detector.rules import PackageRule

        out = (
            "aaa\trefs/tags/35.0.2_Release\n"
            "bbb\trefs/tags/35.0.3_Release\n"
            "ccc\trefs/tags/v2019.01.01\n"
        )
        done = mock.Mock(returncode=0, stdout=out)
        rule = PackageRule(
            pkgname="palemoon",
            backend="tags",
            url="https://example.test/Pale-Moon.git",
            pattern="_Release$",
            options={"version_regex": r"^(\d+(?:\.\d+)+)_Release$"},
        )
        with mock.patch("detector.backends.git_tags.subprocess.run", return_value=done):
            res = GitTagsBackend().detect_latest(None, rule)

        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "35.0.3")

    def test_github_release_asset_date(self):
        import json
        from unittest import mock
        from core.template import TemplateData
        from detector.backends.github import GitHubBackend
        from detector.rules import PackageRule

        tmpl = TemplateData(
            pkgname="trinity-launcher",
            version="20261102",
            revision=1,
            distfiles=["https://github.com/Trinity-LA/Trinity-Launcher/releases/download/latest/Trinity_Launcher-x86_64.AppImage"],
        )
        rule = PackageRule(
            pkgname="trinity-launcher",
            backend="github-release-asset-date",
            url="https://api.github.com/repos/Trinity-LA/Trinity-Launcher/releases/tags/latest",
            pattern=r"^Trinity_Launcher-x86_64\.AppImage$",
        )

        mock_release = {
            "tag_name": "latest",
            "html_url": "https://github.com/Trinity-LA/Trinity-Launcher/releases/tag/latest",
            "assets": [
                {
                    "name": "Trinity_Launcher-x86_64.AppImage",
                    "updated_at": "2026-11-15T23:16:14Z",
                }
            ],
        }

        backend = GitHubBackend()
        with mock.patch("urllib.request.urlopen") as mock_url:
            mock_resp = mock.MagicMock()
            mock_resp.headers.get.return_value = None
            mock_resp.read.return_value = json.dumps(mock_release).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_url.return_value = mock_resp

            res = backend.detect_latest(tmpl, rule)

        self.assertIsNotNone(res)
        self.assertEqual(res.latest_version, "20261115")

    def test_version_without_digits_rejected(self):
        self.assertFalse(DetectionEngine.is_sane_version_transition("20261102", "latest"))
        self.assertFalse(DetectionEngine.is_sane_version_transition("1.0", "nightly"))
        self.assertTrue(DetectionEngine.is_sane_version_transition("20261102", "20261115"))

    def test_compare_versions_string_vs_number(self):
        # Numeric versions must compare newer than non-numeric strings
        self.assertEqual(DetectionEngine.compare_versions("latest", "20261102"), -1)
        self.assertEqual(DetectionEngine.compare_versions("20261115", "20261102"), 1)


if __name__ == "__main__":
    unittest.main()
