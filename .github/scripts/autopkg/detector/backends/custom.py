"""
Specialized upstream detector backends for custom ecosystem manifest, API,
cgit, OSTree, AUR, and multi-component version schemes.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.request
from typing import Optional

from core.template import TemplateData
from detector.backends.base import (
    BaseDetectorBackend,
    DetectionResult,
    get_github_token,
)
from detector.backends.git_tags import GitTagsBackend
from detector.rules import PackageRule


def _http_get_text(url: str, headers: Optional[dict] = None, timeout: int = 15) -> Optional[str]:
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "autopkg-engine/1.0")
    if headers:
        for k, v in headers.items():
            req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    except Exception:
        return None


class AntigravityManifestBackend(BaseDetectorBackend):
    """Parse Antigravity YAML manifest and extract version + _buildid."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        url = (rule.url if rule and rule.url else None) or (
            "https://antigravity-hub-auto-updater-974169037036.us-central1.run.app/manifest/latest-x64-linux.yml"
        )
        body = _http_get_text(url)
        if not body:
            return None

        mv = re.search(r'^version:\s*["\']?([0-9][0-9A-Za-z.]*)["\']?', body, re.MULTILINE)
        mu = re.search(
            r'url:\s*["\']?(https://storage\.googleapis\.com/antigravity-public/antigravity-hub/'
            r'([0-9][0-9A-Za-z.]*)-(\d+)/linux-x64/[^"\'\s]+)["\']?',
            body,
        )
        if not mv:
            return None

        version = mv.group(1)
        extra = {}
        if mu:
            ver_from_url, buildid = mu.group(2), mu.group(3)
            if ver_from_url:
                version = ver_from_url
            extra["named_vars"] = {"_buildid": buildid}

        return DetectionResult(
            latest_version=version,
            download_url=url,
            source_type="antigravity_manifest",
            extra=extra or None,
        )


class ImeCurrentBackend(BaseDetectorBackend):
    """Parse iMe Desktop current2 JSON manifest (major*1e6 + minor*1e3 + patch)."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        url = (rule.url if rule and rule.url else None) or "https://desktop-updates.imem.me/current2"
        body = _http_get_text(url)
        if not body:
            return None
        try:
            data = json.loads(body)
            raw = int(data["linux"]["stable"]["released"])
        except Exception:
            return None

        major, rest = divmod(raw, 1000000)
        minor, patch = divmod(rest, 1000)
        return DetectionResult(
            latest_version=f"{major}.{minor}.{patch}",
            download_url=url,
            source_type="ime_current",
        )


class HalleyTagBackend(BaseDetectorBackend):
    """Track v<ver>-mikuri.<n> tags while preserving numeric Void version."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        url = rule.url if rule and rule.url else "https://github.com/mikuri12/halley.git"
        git_url = url if url.endswith(".git") else f"{url.rstrip('/')}.git"
        try:
            res = subprocess.run(
                ["git", "ls-remote", "--tags", "--refs", git_url],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=20,
                check=False,
            )
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout.strip():
            return None

        matches = []
        for line in res.stdout.splitlines():
            parts = line.strip().split()
            if len(parts) < 2 or not parts[1].startswith("refs/tags/"):
                continue
            tag = parts[1][len("refs/tags/"):]
            m = re.match(r'^v?(\d+(?:\.\d+)+)-mikuri\.(\d+)$', tag)
            if m:
                ver_num, mikuri_num = m.group(1), int(m.group(2))
                key = ([int(x) for x in ver_num.split(".")], mikuri_num)
                matches.append((key, ver_num, tag))

        if not matches:
            return None
        matches.sort(key=lambda item: item[0])
        _, ver, orig_tag = matches[-1]
        return DetectionResult(
            latest_version=ver,
            download_url=git_url,
            source_type="halley_tag",
            extra={"tag": orig_tag},
        )


class LsfgVkCgitBackend(BaseDetectorBackend):
    """Track cgit tags for lsfg-vk with Void 2026.<tag> epoch prefix."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        res = GitTagsBackend().detect_latest(template_data, rule, etag_cache)
        if not res:
            return None
        res.latest_version = f"2026.{res.latest_version}"
        res.source_type = "lsfg_vk_cgit"
        return res


class TracktionAurBackend(BaseDetectorBackend):
    """Query AUR RPC v5 for tracktion-download-manager and derive _debver/_debdir."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        url = (rule.url if rule and rule.url else None) or (
            "https://aur.archlinux.org/rpc/v5/info/tracktion-download-manager"
        )
        body = _http_get_text(url)
        if not body:
            return None
        try:
            data = json.loads(body)
            results = data.get("results") or []
            if not results:
                return None
            raw_v = str(results[0].get("Version", "")).split("-")[0].strip()
        except Exception:
            return None

        if not raw_v or not re.match(r'^\d+(?:\.\d+)+$', raw_v):
            return None

        return DetectionResult(
            latest_version=f"2026.10.{raw_v}",
            download_url=url,
            source_type="tracktion_aur",
            extra={"named_vars": {"_debver": raw_v, "_debdir": raw_v.replace(".", "")}},
        )


class OstreeRefBackend(BaseDetectorBackend):
    """Fetch remote OSTree branch commit SHA and compare against _commit."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        if not rule or not rule.url:
            return None
        body = _http_get_text(rule.url)
        if not body:
            return None
        sha = body.strip().splitlines()[0].strip()
        if not re.match(r'^[0-9a-fA-F]{64}$', sha):
            return None
        return DetectionResult(
            latest_version=sha,
            download_url=rule.url,
            source_type="ostree_ref",
            extra={"commit": sha, "commit_var": "_commit"},
        )


class SereinReleaseBackend(BaseDetectorBackend):
    """Track Serein nightly prereleases mapped to Void 1.0.0preYYYYMMDD.N."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        api_url = (rule.url if rule and rule.url else None) or (
            "https://api.github.com/repos/ViceVerse-cz/Serein/releases"
        )
        headers = {"Accept": "application/vnd.github.v3+json"}
        token = get_github_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        body = _http_get_text(api_url, headers=headers)
        if not body:
            return None
        try:
            releases = json.loads(body)
        except Exception:
            return None
        if not isinstance(releases, list):
            return None

        candidates = []
        for rel in releases:
            tag = (rel.get("tag_name") or "").strip()
            m = re.match(r'^v?(\d+\.\d+\.\d+)-nightly\.(\d{8})\.(\d+)$', tag)
            if not m:
                continue
            assets = [a.get("name", "") for a in rel.get("assets", [])]
            if not any(a.endswith("-Linux-X64.AppImage") for a in assets):
                continue
            base, dt, build = m.group(1), m.group(2), m.group(3)
            void_ver = f"{base}pre{dt}.{build}"
            sort_key = ([int(x) for x in base.split(".")], int(dt), int(build))
            candidates.append((sort_key, void_ver, tag, rel.get("html_url")))

        if not candidates:
            return None
        candidates.sort(key=lambda c: c[0])
        _, latest_ver, orig_tag, html_url = candidates[-1]
        return DetectionResult(
            latest_version=latest_ver,
            download_url=html_url or api_url,
            source_type="serein_release",
            extra={"tag": orig_tag},
        )


class VscodeApiBackend(BaseDetectorBackend):
    """Query Microsoft VS Code update API and extract version + _commit/_ts."""

    def detect_latest(
        self,
        template_data: TemplateData,
        rule: Optional[PackageRule] = None,
        etag_cache: Optional[dict] = None,
    ) -> Optional[DetectionResult]:
        url = (rule.url if rule and rule.url else None) or (
            "https://update.code.visualstudio.com/api/update/linux-x64/stable/latest"
        )
        body = _http_get_text(url)
        if not body:
            return None
        try:
            data = json.loads(body)
            ver = str(data.get("name", "")).strip()
            dl = str(data.get("url", "")).strip()
        except Exception:
            return None

        m = re.search(r'/stable/([0-9a-f]+)/code-stable-x64-(\d+)\.tar\.gz', dl)
        if not m or not ver:
            return None

        return DetectionResult(
            latest_version=ver,
            download_url=dl,
            source_type="vscode_api",
            extra={"named_vars": {"_commit": m.group(1), "_timestamp": m.group(2)}},
        )
