#!/usr/bin/env python3
"""
Surgical, non-destructive package metadata sync from z-packages to neko-pkgs.

Preserves neko-pkgs comments, indentation, maintainer=, extra files, and
intentional forks/divergences. Refuses blind version bumps when z-packages also
made structural changes outside metadata (e.g. do_install() or files/).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

AUTOPKG_DIR = Path(__file__).resolve().parent / "autopkg"
if str(AUTOPKG_DIR) not in sys.path:
    sys.path.insert(0, str(AUTOPKG_DIR))

from core.template import TemplateData, TemplateEditor
from detector.backends.base import verify_distfile_url

# Intentional forks, divergent recipes, and excluded proprietary DKMS blobs.
EXCLUDED_PACKAGES: Set[str] = {
    "kasha-installer",
    "matrix-asm",
    "noctalia",
    "nvidia-610-nonfree",
    "nvidia-open-620",
    "vouru",
}

SYNC_EXTRA_VARS: Tuple[str, ...] = (
    "_commit",
    "_gitcommit",
    "_githash",
    "_sha",
    "_v_commit",
    "_tag",
    "_buildid",
    "_timestamp",
    "_subver",
    "_ver",
    "_debver",
)

METADATA_KEYS: Set[str] = {"version", "revision", "checksum", *SYNC_EXTRA_VARS}


def extract_var(raw: str, name: str) -> Optional[str]:
    m = re.search(rf'(?m)^\s*{re.escape(name)}=(?:"([^"]*)"|\'([^\']*)\'|([^\s#]+))', raw)
    if not m:
        return None
    return next((g for g in m.groups() if g is not None), "")


def _normalize_distfile_pattern(raw_df: str, tmpl: TemplateData) -> str:
    """Normalize a distfile URL to compare upstream source identity across repos."""
    url = raw_df.split(">")[0].strip()
    url = url.replace("${pkgname}", tmpl.pkgname).replace("$pkgname", tmpl.pkgname)
    for var in SYNC_EXTRA_VARS:
        url = url.replace(f"${{{var}}}", "<VAR>").replace(f"${var}", "<VAR>")
    url = url.replace("${version}", "<VER>").replace("$version", "<VER>")
    if tmpl.version:
        url = url.replace(tmpl.version, "<VER>")
    # Expand non-version private variables like _site / _base so matching sources align.
    vars_dict = TemplateEditor.resolve_vars_for_version(tmpl, "<VER>")
    for k, v in vars_dict.items():
        if k in ("pkgname", "version", "revision") or k in SYNC_EXTRA_VARS:
            continue
        url = url.replace(f"${{{k}}}", v)
    return url.replace("refs/tags/", "")


def sources_match(z_tmpl: TemplateData, n_tmpl: TemplateData) -> bool:
    if len(z_tmpl.raw_distfiles) != len(n_tmpl.raw_distfiles):
        return False
    if not z_tmpl.raw_distfiles:
        return z_tmpl.version == n_tmpl.version
    for z_df, n_df in zip(z_tmpl.raw_distfiles, n_tmpl.raw_distfiles):
        if _normalize_distfile_pattern(z_df, z_tmpl) != _normalize_distfile_pattern(n_df, n_tmpl):
            return False
    return True


def has_structural_git_change(
    z_repo: Path, pkg: str, z_before: str, z_after: str
) -> Optional[str]:
    """Return reason if z_before..z_after touched files or non-metadata lines."""
    if not z_before or not z_after or z_before == "0" * 40:
        return None
    files_res = subprocess.run(
        ["git", "-C", str(z_repo), "diff", "--name-only", z_before, z_after, "--", f"srcpkgs/{pkg}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if files_res.returncode != 0:
        return None
    changed_files = [ln.strip() for ln in files_res.stdout.splitlines() if ln.strip()]
    if not changed_files:
        return None
    non_template = [f for f in changed_files if f != f"srcpkgs/{pkg}/template"]
    if non_template:
        return f"archivos auxiliares modificados: {', '.join(non_template)}"

    diff_res = subprocess.run(
        ["git", "-C", str(z_repo), "diff", "-U0", z_before, z_after, "--", f"srcpkgs/{pkg}/template"],
        capture_output=True,
        text=True,
        check=False,
    )
    if diff_res.returncode != 0:
        return None
    for line in diff_res.stdout.splitlines():
        if line.startswith(("+++", "---", "@@", "diff ", "index ")):
            continue
        if not line.startswith(("+", "-")):
            continue
        body = line[1:].strip()
        if not body or body.startswith("#"):
            continue
        m = re.match(r'^([a-zA-Z_][a-zA-Z0-9_]*)=', body)
        if not m or m.group(1) not in METADATA_KEYS:
            return f"cambio estructural en template: {body[:80]}"
    return None


def validate_template_file(
    tmpl_path: Path, tmpl_after: TemplateData, skip_url_check: bool = False
) -> Optional[str]:
    res_bash = subprocess.run(
        ["bash", "-n", str(tmpl_path)], capture_output=True, text=True, check=False
    )
    if res_bash.returncode != 0:
        return f"bash -n falló: {res_bash.stderr.strip()}"

    xlint = shutil.which("xlint")
    if xlint:
        res_xlint = subprocess.run(
            [xlint, str(tmpl_path)], capture_output=True, text=True, check=False
        )
        if res_xlint.returncode != 0:
            out = (res_xlint.stderr + " " + res_xlint.stdout).strip()
            return f"xlint falló: {out}"

    if not skip_url_check:
        for df in tmpl_after.distfiles:
            url = df.split(">")[0].strip()
            if not verify_distfile_url(url, timeout=12):
                return f"URL inaccesible: {url}"
    return None


def _version_key(version: str) -> tuple:
    return tuple(
        (0, int(p)) if p.isdigit() else (1, p)
        for p in re.split(r"(\d+)", version)
        if p
    )


def _github_slug(tmpl: TemplateData) -> Optional[str]:
    for df in tmpl.raw_distfiles or []:
        m = re.search(r"github\.com/([^/]+/[^/]+)/(?:archive|releases)/", df)
        if m:
            return m.group(1).removesuffix(".git")
    return None


def _github_commit_date(slug: str, sha: str) -> Optional[str]:
    url = f"https://api.github.com/repos/{slug}/commits/{sha}"
    headers = {
        "User-Agent": "autopkg-sync/1.0",
        "Accept": "application/vnd.github.v3+json",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        commit = data.get("commit", {})
        return (
            commit.get("committer", {}).get("date")
            or commit.get("author", {}).get("date")
        )
    except Exception:
        return None


def compute_sync_plan(
    z_tmpl: TemplateData, n_tmpl: TemplateData
) -> Tuple[Optional[dict], Optional[str]]:
    """Return (update_kwargs, skip_reason)."""
    z_extra: Dict[str, str] = {}
    n_extra: Dict[str, str] = {}
    for var in SYNC_EXTRA_VARS:
        zv = extract_var(z_tmpl.raw_content, var)
        nv = extract_var(n_tmpl.raw_content, var)
        if zv is not None:
            z_extra[var] = zv
        if nv is not None:
            n_extra[var] = nv

    changed_vars = {k: v for k, v in z_extra.items() if k in n_extra and n_extra[k] != v}
    same_version = z_tmpl.version == n_tmpl.version
    same_checksums = z_tmpl.checksums == n_tmpl.checksums
    if same_version and same_checksums and not changed_vars:
        return None, None

    if not same_version and _version_key(z_tmpl.version) < _version_key(n_tmpl.version):
        return (
            None,
            f"neko-pkgs tiene versión más reciente ({n_tmpl.version} > {z_tmpl.version})",
        )

    if same_version and not same_checksums:
        for var, zval in z_extra.items():
            nval = n_extra.get(var)
            if not nval or nval == zval:
                continue
            if not (re.fullmatch(r"[0-9a-f]{40}", zval) and re.fullmatch(r"[0-9a-f]{40}", nval)):
                continue
            slug = _github_slug(z_tmpl) or _github_slug(n_tmpl)
            if not slug:
                continue
            zdate = _github_commit_date(slug, zval)
            ndate = _github_commit_date(slug, nval)
            if zdate and ndate and ndate > zdate:
                return (
                    None,
                    f"neko-pkgs tiene commit más reciente ({nval[:7]} > {zval[:7]})",
                )

    if not sources_match(z_tmpl, n_tmpl):
        return None, "distfiles/fuente divergente respecto a z-packages"

    # Reject partial variable mismatch (e.g. z-packages introduced a new _var used in distfiles).
    missing_in_neko = set(z_extra) - set(n_extra)
    if missing_in_neko:
        return None, f"variables privadas no presentes en neko-pkgs: {', '.join(sorted(missing_in_neko))}"

    if not z_tmpl.checksums and z_tmpl.distfiles:
        return None, "z-packages no tiene checksums"

    new_rev = 1 if not same_version else (n_tmpl.revision + 1)
    return (
        {
            "new_version": z_tmpl.version,
            "new_revision": new_rev,
            "new_checksum": z_tmpl.checksums if z_tmpl.checksums else None,
            "additional_vars": changed_vars or None,
        },
        None,
    )


def sync_repositories(
    z_repo: Path,
    neko_repo: Path,
    packages: Optional[List[str]] = None,
    z_before: str = "",
    z_after: str = "",
    dry_run: bool = False,
    skip_url_check: bool = False,
) -> dict:
    z_srcpkgs = z_repo / "srcpkgs"
    if packages:
        candidates = sorted(set(packages))
    else:
        candidates = sorted(
            d.name
            for d in z_srcpkgs.iterdir()
            if d.is_dir() and not d.is_symlink() and (d / "template").is_file()
        )

    report = {
        "synced": [],
        "skipped_excluded": [],
        "skipped_divergent": [],
        "skipped_structural": [],
        "failed": [],
    }

    for pkg in candidates:
        if pkg in EXCLUDED_PACKAGES:
            if (neko_repo / pkg / "template").is_file():
                report["skipped_excluded"].append(pkg)
            continue

        z_dir = z_srcpkgs / pkg
        n_dir = neko_repo / pkg
        z_tmpl_path = z_dir / "template"
        n_tmpl_path = n_dir / "template"
        if z_dir.is_symlink() or n_dir.is_symlink():
            continue
        if not z_tmpl_path.is_file() or not n_tmpl_path.is_file():
            continue

        try:
            z_tmpl = TemplateEditor.parse_file(z_tmpl_path)
            n_tmpl = TemplateEditor.parse_file(n_tmpl_path)
        except Exception as exc:
            report["failed"].append({"pkg": pkg, "reason": f"parse error: {exc}"})
            continue

        if z_tmpl.broken:
            report["skipped_excluded"].append(pkg)
            continue

        plan, skip_reason = compute_sync_plan(z_tmpl, n_tmpl)
        if skip_reason:
            report["skipped_divergent"].append({"pkg": pkg, "reason": skip_reason})
            continue
        if not plan:
            continue

        struct_reason = has_structural_git_change(z_repo, pkg, z_before, z_after)
        if struct_reason:
            report["skipped_structural"].append({"pkg": pkg, "reason": struct_reason})
            continue

        old_ver = f"{n_tmpl.version}_{n_tmpl.revision}"
        new_ver = f"{plan['new_version']}_{plan['new_revision']}"

        if dry_run:
            report["synced"].append({"pkg": pkg, "from": old_ver, "to": new_ver})
            continue

        original = n_tmpl_path.read_text(encoding="utf-8", errors="replace")
        try:
            TemplateEditor.update_file(
                n_tmpl_path,
                new_version=plan["new_version"],
                new_revision=plan["new_revision"],
                new_checksum=plan["new_checksum"],
                additional_vars=plan["additional_vars"],
            )
            after_tmpl = TemplateEditor.parse_file(n_tmpl_path)
            err = validate_template_file(n_tmpl_path, after_tmpl, skip_url_check=skip_url_check)
            if err:
                n_tmpl_path.write_text(original, encoding="utf-8")
                report["failed"].append({"pkg": pkg, "reason": err})
                continue
        except Exception as exc:
            n_tmpl_path.write_text(original, encoding="utf-8")
            report["failed"].append({"pkg": pkg, "reason": str(exc)})
            continue

        report["synced"].append({"pkg": pkg, "from": old_ver, "to": new_ver})

    return report


def write_summary(report: dict, summary_path: Path, dry_run: bool) -> None:
    lines = ["## Sync z-packages -> SrDicov/neko-pkgs (`sync/from-z-packages`)", ""]
    mode = " (dry-run)" if dry_run else ""
    lines.append(f"- **Sincronizados{mode}:** {len(report['synced'])}")
    if report["synced"]:
        lines.append("")
        lines.append("| Paquete | Anterior | Nuevo |")
        lines.append("| --- | --- | --- |")
        for item in report["synced"]:
            lines.append(f"| `{item['pkg']}` | `{item['from']}` | `{item['to']}` |")
    if report["skipped_structural"]:
        lines.append("")
        lines.append("### Requieren revisión estructural manual (no tocados)")
        for item in report["skipped_structural"]:
            lines.append(f"- `{item['pkg']}`: {item['reason']}")
    if report["skipped_divergent"]:
        lines.append("")
        lines.append("### Omitidos por divergencia")
        for item in report["skipped_divergent"]:
            lines.append(f"- `{item['pkg']}`: {item['reason']}")
    if report["failed"]:
        lines.append("")
        lines.append("### Fallos de validación (revertidos)")
        for item in report["failed"]:
            lines.append(f"- `{item['pkg']}`: {item['reason']}")
    lines.append("")
    lines.append(
        "- Compare upstream: https://github.com/Neko-Void-Linux/neko-pkgs/compare/main...SrDicov:neko-pkgs:sync/from-z-packages"
    )
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync verified package metadata from z-packages to neko-pkgs")
    parser.add_argument("--z-repo", default=".", help="Path to z-packages repo")
    parser.add_argument("--neko-repo", required=True, help="Path to neko-pkgs repo")
    parser.add_argument("--z-before", default="", help="Git SHA before push in z-packages")
    parser.add_argument("--z-after", default="", help="Git SHA after push in z-packages")
    parser.add_argument("--dry-run", action="store_true", help="Do not modify neko-pkgs")
    parser.add_argument("--skip-url-check", action="store_true", help="Skip HTTP 200 verification")
    parser.add_argument("--summary-file", default=None, help="Append Markdown report here")
    parser.add_argument("packages", nargs="*", help="Optional subset of packages")
    args = parser.parse_args()

    report = sync_repositories(
        z_repo=Path(args.z_repo).resolve(),
        neko_repo=Path(args.neko_repo).resolve(),
        packages=args.packages or None,
        z_before=args.z_before,
        z_after=args.z_after,
        dry_run=args.dry_run,
        skip_url_check=args.skip_url_check,
    )
    if args.summary_file:
        write_summary(report, Path(args.summary_file), dry_run=args.dry_run)
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 1 if report["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
