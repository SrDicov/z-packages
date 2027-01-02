#!/usr/bin/env python3
"""Render the consolidated neko-pkgs PR body from the upstream PR template.

The body is generated deterministically from git metadata and the sync report:
no free-form AI prose is added. Sections, checkboxes and structure come from
neko-pkgs/.github/pull_request_template.md so automated PRs follow the
repository template requested by maintainers.
"""

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


DEFAULT_TEMPLATE = """## Description
<!-- Briefly describe what this PR does (e.g., adds a new package, updates version, fixes build/patches). -->

## Package(s) Affected
<!-- List the package name(s) and version(s) modified or added in this PR. -->
- `package-name` (`version_revision`)

## Type of Change
- [ ] New package
- [ ] Package update
- [ ] Bug fix / patch
- [ ] Build system or template cleanup

## Checklist
- [ ] I read [AI-POLICY](https://github.com/Neko-Void-Linux/Neko-Void/blob/main/.github/AI_POLICY.md)
- [ ] The package builds cleanly with `./xbps-src pkg <package_name>`
- [ ] `xlint` passes without errors or unexpected warnings
- [ ] Checksums (`checksum`) and `homepage` / `distfiles` are valid
- [ ] Runtime dependencies (`depends`) and build dependencies (`makedepends` / `hostmakedepends`) are properly declared
- [ ] Tested installing and running the resulting `.xbps` package locally

## Build Logs
<!-- Paste the relevant output of `./xbps-src pkg <package_name>` or attach a link to the CI workflow run. -->
<details>
<summary>Click to expand build logs</summary>

```text
Paste build logs here
"""


def git_out(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.stdout if res.returncode == 0 else ""


def git_show(repo: Path, ref: str, path: str) -> str:
    return git_out(repo, "show", f"{ref}:{path}")


def template_version_revision(text: str) -> str:
    def var(name: str) -> Optional[str]:
        m = re.search(rf'(?m)^\s*{name}=("?)([^"\n]*)\1', text)
        return m.group(2).strip() if m else None

    version = var("version")
    revision = var("revision")
    if version and revision is not None:
        return f"{version}_{revision}"
    return version or "unknown"


def parse_diff(repo: Path, base: str, head: str) -> Tuple[Dict[str, dict], List[str], bool]:
    """Return changed packages, non-package paths and whether changes exist."""
    raw = git_out(repo, "diff", "--name-status", base, head)
    packages: Dict[str, dict] = {}
    non_package: List[str] = []

    for line in raw.splitlines():
        parts = line.split("\t")
        if not parts or not parts[0]:
            continue
        status = parts[0][0]
        if status in ("R", "C") and len(parts) >= 3:
            old_path, new_path = parts[1], parts[2]
        else:
            old_path = new_path = parts[1] if len(parts) >= 2 else ""
        if not new_path:
            continue

        segs = new_path.split("/")
        if len(segs) >= 2 and not new_path.startswith(".github/"):
            pkg = segs[0]
            entry = packages.setdefault(
                pkg,
                {
                    "statuses": set(),
                    "template_changed": False,
                    "files_changed": False,
                },
            )
            entry["statuses"].add(status)
            if len(segs) == 2 and segs[1] == "template":
                entry["template_changed"] = True
            else:
                entry["files_changed"] = True
        else:
            non_package.append(new_path)

    return packages, non_package, bool(raw.strip())


def render(
    repo: Path,
    base: str,
    head: str,
    report_path: Optional[Path],
    run_url: str,
    description: str,
    xlint_verified: bool,
) -> str:
    template_path = repo / ".github" / "pull_request_template.md"
    template = template_path.read_text(encoding="utf-8", errors="replace") if template_path.is_file() else DEFAULT_TEMPLATE

    packages, non_package, has_changes = parse_diff(repo, base, head)

    report_synced: List[dict] = []
    if report_path and report_path.is_file():
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("synced"), list):
                report_synced = [x for x in data["synced"] if isinstance(x, dict)]
        except Exception:
            report_synced = []

    # Include packages present in sync-report even if the diff is unavailable.
    for item in report_synced:
        pkg = item.get("pkg")
        if not isinstance(pkg, str) or not pkg:
            continue
        entry = packages.setdefault(
            pkg,
            {"statuses": set(), "template_changed": False, "files_changed": False},
        )
        entry["template_changed"] = True

    pkg_lines: List[str] = []
    new_pkg = False
    package_update = False
    bugfix = False

    for pkg in sorted(packages):
        entry = packages[pkg]
        old_tpl = git_show(repo, base, f"{pkg}/template")
        new_tpl = git_show(repo, head, f"{pkg}/template")
        old_ver = template_version_revision(old_tpl) if old_tpl else ""
        new_ver = template_version_revision(new_tpl) if new_tpl else ""

        if not old_tpl and new_tpl:
            new_pkg = True
        if old_ver and new_ver and old_ver != new_ver:
            package_update = True
        if old_ver and new_ver and old_ver == new_ver and (entry["template_changed"] or entry["files_changed"]):
            bugfix = True
        if entry["files_changed"] and not entry["template_changed"]:
            bugfix = True

        if new_tpl:
            pkg_lines.append(f"- `{pkg}` (`{new_ver or 'unknown'}`)")
        elif old_tpl:
            pkg_lines.append(f"- `{pkg}` (`{old_ver}` removed)")
        else:
            pkg_lines.append(f"- `{pkg}`")

    if not pkg_lines:
        for item in report_synced:
            pkg = item.get("pkg")
            to_ver = item.get("to")
            if isinstance(pkg, str) and pkg:
                pkg_lines.append(f"- `{pkg}` (`{to_ver}`)" if to_ver else f"- `{pkg}`")

    cleanup = bool(non_package)

    if not description.strip():
        count = len(report_synced) if report_synced else len(packages)
        short_sha = git_out(repo, "rev-parse", "--short", head).strip() or head[:7]
        if count:
            description = f"Sync from `z-packages` ({count} package(s), commit `{short_sha}`)."
        else:
            description = f"Sync from `z-packages` (commit `{short_sha}`)."

    # Split template into preamble + sections preserving original headings.
    matches = list(re.finditer(r"(?m)^## (.+)$", template))
    sections: List[Tuple[str, str]] = []
    if matches:
        preamble = template[: matches[0].start()]
        for idx, m in enumerate(matches):
            end = matches[idx + 1].start() if idx + 1 < len(matches) else len(template)
            sections.append((m.group(1).strip(), template[m.end() : end]))
    else:
        preamble = ""
        sections = []

    def toggle(line: str, enabled: bool) -> str:
        if re.match(r"^\s*-\s*\[[ xX]\]", line):
            return re.sub(r"\[[ xX]\]", "[x]" if enabled else "[ ]", line, count=1)
        return line

    rendered_sections: List[str] = []
    for title, content in sections:
        low = title.lower()
        if low.startswith("description"):
            new_content = f"\n{description.strip()}\n\n"
        elif low.startswith("package"):
            new_content = "\n" + "\n".join(pkg_lines) + "\n\n" if pkg_lines else "\n- _None_\n\n"
        elif low.startswith("type of change"):
            lines = []
            for line in content.splitlines():
                label = re.sub(r"^\s*-\s*\[[ xX]\]\s*", "", line).strip().lower()
                enabled = False
                if "new package" in label:
                    enabled = new_pkg
                elif "package update" in label:
                    enabled = package_update
                elif "bug fix" in label or "patch" in label:
                    enabled = bugfix
                elif "build system" in label or "cleanup" in label:
                    enabled = cleanup
                lines.append(toggle(line, enabled))
            new_content = "\n".join(lines) + "\n\n"
        elif low.startswith("checklist"):
            lines = []
            for line in content.splitlines():
                if "xlint" in line.lower():
                    lines.append(toggle(line, xlint_verified))
                else:
                    lines.append(line)
            new_content = "\n".join(lines) + "\n\n"
        elif low.startswith("build logs"):
            log_lines = [f"Workflow run: {run_url}" if run_url else "Workflow run: (not available)"]
            head_sha = git_out(repo, "rev-parse", head).strip() or head
            log_lines.append(f"Commit: {head_sha}")
            if pkg_lines:
                log_lines.append("Packages: " + ", ".join(re.sub(r"^- `([^`]+)`.*", r"\1", x) for x in pkg_lines))
            new_content = (
                "\n<details>\n<summary>Click to expand build logs</summary>\n\n"
                "```text\n" + "\n".join(log_lines) + "\n```\n\n</details>\n"
            )
        else:
            new_content = content

        rendered_sections.append(f"## {title}\n{new_content}")

    if not rendered_sections:
        body = template
    else:
        body = preamble + "".join(rendered_sections)

    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    body = re.sub(r"[ \t]+\n", "\n", body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip() + "\n"
    return body


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="Path to neko-pkgs clone")
    parser.add_argument("--base", default="upstream/main", help="Base ref (upstream/main)")
    parser.add_argument("--head", default="sync/from-z-packages", help="Head branch/ref")
    parser.add_argument("--report", default="", help="Path to sync-report.json")
    parser.add_argument("--run-url", default="", help="URL of the CI workflow run")
    parser.add_argument("--description", default="", help="Optional human-written description")
    parser.add_argument("--xlint-verified", action="store_true", help="Mark xlint checklist item as verified")
    parser.add_argument("--output", default="", help="Write body to file instead of stdout")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    report_path = Path(args.report) if args.report else None
    body = render(
        repo=repo,
        base=args.base,
        head=args.head,
        report_path=report_path,
        run_url=args.run_url,
        description=args.description,
        xlint_verified=args.xlint_verified,
    )
    if args.output:
        Path(args.output).write_text(body, encoding="utf-8")
    else:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
