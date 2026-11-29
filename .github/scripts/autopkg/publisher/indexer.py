"""
Repository Indexer, Key Management, and Signing for Void Linux xbps repositories.

Implements all battle-tested invariants from z-repo:
1. Prunes old duplicate versions/revisions of packages.
2. Signs .xbps packages with private key.
3. Cleans and generates repodata (xbps-rindex).
4. Generates <md5_fingerprint>.plist for automatic key trusting in /var/db/xbps/keys/.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
import os
import plistlib
import re
import shutil
import struct
import subprocess
import tarfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("autopkg.publisher.indexer")


@dataclass
class KeyInfo:
    privkey_path: Path
    pubkey_path: Path
    fingerprint: str
    plist_path: Path
    bits: int
    signed_by: str


class RepoIndexer:
    def __init__(
        self,
        binpkgs_dir: str | Path,
        arch: str = "x86_64",
        signed_by: str = "Void Package Auto-Builder <autobuild@local>",
    ) -> None:
        self.binpkgs_dir = Path(binpkgs_dir).resolve()
        self.arch = arch
        self.signed_by = signed_by

    def prune_old_versions(self) -> List[Path]:
        """
        Keep only the newest <pkg>-<ver>_<rev> per pkgname.
        Returns the list of removed files.
        """
        removed: List[Path] = []
        pkgs = defaultdict(list)

        pattern = re.compile(rf"^(.+)-([^-]+)_([^.]+)\.{re.escape(self.arch)}\.xbps$")

        for f in self.binpkgs_dir.glob(f"*.{self.arch}.xbps"):
            m = pattern.match(f.name)
            if m:
                pkgname = m.group(1)
                ver = m.group(2)
                rev_str = m.group(3)
                try:
                    rev = int(rev_str)
                except ValueError:
                    rev = 0
                pkgs[pkgname].append((ver, rev, f))

        def version_key(v: str) -> tuple:
            return tuple(
                (0, int(p)) if p.isdigit() else (1, p)
                for p in re.findall(r"\d+|[A-Za-z]+", v)
            )

        for name, versions in pkgs.items():
            if len(versions) <= 1:
                continue
            # Sort by version tuple, then integer revision
            versions.sort(key=lambda t: (version_key(t[0]), t[1]))
            # All except the last are older and should be pruned
            for _, _, old_file in versions[:-1]:
                for ext in ("", ".sig2", ".sig"):
                    target = Path(str(old_file) + ext)
                    if target.is_file():
                        try:
                            target.unlink()
                            removed.append(target)
                            logger.info("Pruned old package artifact: %s", target.name)
                        except OSError:
                            pass

        return removed

    def sign_and_index(
        self,
        privkey_pem: str | Path,
        pubkey_name: str = "repo.pub",
        clean_repodata: bool = False,
    ) -> Optional[KeyInfo]:
        """
        Signs all packages, generates clean or incremental repodata, and creates <fingerprint>.plist.
        In incremental mode (default), existing *-repodata is preserved and xbps-rindex -a appends/updates.
        """
        # Ensure private key is accessible
        if isinstance(privkey_pem, str) and not Path(privkey_pem).is_file():
            # Treat as PEM string content
            key_path = Path("/tmp/autopkg_privkey.pem")
            key_path.write_text(privkey_pem, encoding="utf-8")
            key_path.chmod(0o600)
        else:
            key_path = Path(privkey_pem).resolve()

        # Derive public key and fingerprint
        key_info = self._generate_key_metadata(key_path, pubkey_name)
        if not key_info:
            logger.error("Failed to generate key metadata and plist")
            return None

        xbps_files = list(self.binpkgs_dir.glob(f"*.{self.arch}.xbps"))
        if not xbps_files:
            logger.warning("No xbps packages found to index in %s", self.binpkgs_dir)
            return key_info

        # In incremental mode, filter out packages that are already indexed in existing_repodata
        # with identical pkgver and sha256 checksum (e.g. seeded dependencies from the release).
        # Re-signing them would change their sha256 while xbps-rindex -a skips updating them in index.plist.
        if not clean_repodata:
            existing_repodata = self.binpkgs_dir / f"{self.arch}-repodata"
            if existing_repodata.is_file():
                from publisher.validator import RepoValidator
                existing_index = RepoValidator._extract_index_plist(existing_repodata)
                if existing_index:
                    pkg_pattern = re.compile(rf"^(.+)-([0-9a-zA-Z][a-zA-Z0-9_\.]*_\d+)\.{re.escape(self.arch)}\.xbps$")
                    filtered_files: List[Path] = []
                    for f in xbps_files:
                        m = pkg_pattern.match(f.name)
                        if m:
                            pkgname = m.group(1)
                            pkgver = f"{pkgname}-{m.group(2)}"
                            if pkgname in existing_index:
                                entry = existing_index[pkgname]
                                if entry.get("pkgver") == pkgver:
                                    current_sha = RepoValidator._compute_sha256(f)
                                    if entry.get("filename-sha256") == current_sha:
                                        logger.info(
                                            "Skipping re-signing of pre-existing identical package: %s (already published in release)",
                                            f.name,
                                        )
                                        try:
                                            f.unlink()
                                            for sig_ext in (".sig", ".sig2"):
                                                sig_f = f.parent / f"{f.name}{sig_ext}"
                                                if sig_f.is_file():
                                                    sig_f.unlink()
                                        except OSError:
                                            pass
                                        continue
                        filtered_files.append(f)
                    xbps_files = filtered_files
                    if not xbps_files:
                        logger.info("All xbps files in %s were pre-existing identical dependencies; nothing new to index.", self.binpkgs_dir)
                        return key_info

        # 1. Sign all .xbps packages
        # Remove leftover signatures from retired keys
        for sig in self.binpkgs_dir.glob(f"*.{self.arch}.xbps.sig2"):
            try:
                sig.unlink()
            except OSError:
                pass

        sign_cmd = [
            "xbps-rindex", "--sign-pkg",
            "--privkey", str(key_path),
        ] + [f.name for f in xbps_files]
        subprocess.run(sign_cmd, cwd=str(self.binpkgs_dir), check=False)

        # 2. Update repodata (Preserve existing repodata in incremental mode)
        if clean_repodata:
            for old_repodata in self.binpkgs_dir.glob("*-repodata*"):
                try:
                    old_repodata.unlink()
                except OSError:
                    pass
        else:
            # Only remove existing signature so xbps-rindex --sign creates a fresh signature
            for old_sig in self.binpkgs_dir.glob("*-repodata*.sig*"):
                try:
                    old_sig.unlink()
                except OSError:
                    pass
            # Sanitize existing repodata to promote stalled staged packages and strip bogus system shlibs
            self._sanitize_existing_repodata()

        add_cmd = ["xbps-rindex", "-f", "-a"] + [f.name for f in xbps_files]
        res_add = subprocess.run(add_cmd, cwd=str(self.binpkgs_dir), check=False)
        if res_add.returncode != 0:
            logger.error("xbps-rindex -a failed with code %d", res_add.returncode)
            raise RuntimeError(f"xbps-rindex -a failed with code {res_add.returncode}")

        # Commit any packages that xbps-rindex diverted to stage.plist
        self._commit_staged_repodata()

        # 3. Sign the repository metadata
        sign_repo_cmd = [
            "xbps-rindex", "--sign",
            "--signedby", self.signed_by,
            "--privkey", str(key_path),
            ".",
        ]
        res_sign = subprocess.run(sign_repo_cmd, cwd=str(self.binpkgs_dir), check=False)
        if res_sign.returncode != 0:
            logger.error("xbps-rindex --sign failed with code %d", res_sign.returncode)
            raise RuntimeError(f"xbps-rindex --sign failed with code {res_sign.returncode}")

        # Clean up any leftover xbps lock files
        for lock in self.binpkgs_dir.glob("*-repodata*.lock"):
            try:
                lock.unlink()
            except OSError:
                pass

        return key_info

    @staticmethod
    def _rsa_pubkey_fingerprint(pub_bytes: bytes) -> Optional[Tuple[str, int]]:
        """Compute RFC 4253 / XBPS MD5 fingerprint and bit size from PKCS#8 RSA PEM."""
        try:
            lines = [
                ln.strip()
                for ln in pub_bytes.splitlines()
                if ln.strip() and not ln.startswith(b"-----")
            ]
            spki_der = base64.b64decode(b"".join(lines))

            def read_tlv(buf: bytes, pos: int) -> Tuple[int, bytes, int]:
                tag = buf[pos]
                pos += 1
                length = buf[pos]
                pos += 1
                if length & 0x80:
                    nbytes = length & 0x7F
                    length = int.from_bytes(buf[pos:pos + nbytes], "big")
                    pos += nbytes
                return tag, buf[pos:pos + length], pos + length

            def to_mpint(raw_int: bytes) -> bytes:
                val = int.from_bytes(raw_int, "big")
                if val == 0:
                    return b""
                out = val.to_bytes((val.bit_length() + 7) // 8, "big")
                return (b"\x00" + out) if (out[0] & 0x80) else out

            def ssh_str(data: bytes) -> bytes:
                return struct.pack(">I", len(data)) + data

            tag, seq_val, _ = read_tlv(spki_der, 0)
            if tag != 0x30:
                return None
            _, _, p = read_tlv(seq_val, 0)
            tag, bitstr, _ = read_tlv(seq_val, p)
            if tag != 0x03 or not bitstr or bitstr[0] != 0:
                return None
            tag, rsa_seq, _ = read_tlv(bitstr[1:], 0)
            if tag != 0x30:
                return None
            t_n, n_bytes, p2 = read_tlv(rsa_seq, 0)
            t_e, e_bytes, _ = read_tlv(rsa_seq, p2)
            if t_n != 0x02 or t_e != 0x02:
                return None

            bits = int.from_bytes(n_bytes, "big").bit_length()
            wire = ssh_str(b"ssh-rsa") + ssh_str(to_mpint(e_bytes)) + ssh_str(to_mpint(n_bytes))
            digest = hashlib.md5(wire).hexdigest()
            fp = ":".join(digest[i:i + 2] for i in range(0, 32, 2))
            return fp, bits
        except Exception:
            return None

    def _generate_key_metadata(self, privkey_path: Path, pubkey_name: str) -> Optional[KeyInfo]:
        """Derive public key in PEM, compute MD5 fingerprint, and generate <fp>.plist."""
        pubkey_path = self.binpkgs_dir / pubkey_name

        try:
            res = subprocess.run(
                ["openssl", "pkey", "-in", str(privkey_path), "-pubout"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            pub_bytes = res.stdout
            pubkey_path.write_bytes(pub_bytes)

            fingerprint = ""
            bits = 0

            # Primary pure-Python RFC 4253 computation (works in minimal containers without openssh)
            parsed = self._rsa_pubkey_fingerprint(pub_bytes)
            if parsed is not None:
                fingerprint, bits = parsed
            elif shutil.which("ssh-keygen"):
                p1 = subprocess.Popen(
                    ["ssh-keygen", "-i", "-m", "PKCS8", "-f", str(pubkey_path)],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                p2 = subprocess.Popen(
                    ["ssh-keygen", "-lf", "-", "-E", "md5"],
                    stdin=p1.stdout,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                if p1.stdout:
                    p1.stdout.close()
                if p1.stderr:
                    p1.stderr.close()
                out, _ = p2.communicate()
                p1.wait()
                parts = out.strip().split()
                bits = int(parts[0]) if parts and parts[0].isdigit() else 0
                fp_raw = parts[1] if len(parts) > 1 else ""
                fingerprint = fp_raw[4:] if fp_raw.startswith("MD5:") else fp_raw

            if not fingerprint:
                logger.warning("Falling back to MD5 of public SPKI DER for non-RSA key")
                der_bytes = self._pem_to_der(pub_bytes.decode("utf-8", errors="replace"))
                if not der_bytes:
                    return None
                md5_hex = hashlib.md5(der_bytes).hexdigest()
                fingerprint = ":".join(md5_hex[i:i + 2] for i in range(0, len(md5_hex), 2))
                bits = bits or 4096

            plist_data = {
                "public-key": pub_bytes,
                "public-key-size": bits or 4096,
                "signature-by": self.signed_by,
            }
            plist_path = self.binpkgs_dir / f"{fingerprint}.plist"
            with open(plist_path, "wb") as f:
                plistlib.dump(plist_data, f, fmt=plistlib.FMT_XML)

            return KeyInfo(
                privkey_path=privkey_path,
                pubkey_path=pubkey_path,
                fingerprint=fingerprint,
                plist_path=plist_path,
                bits=bits or 4096,
                signed_by=self.signed_by,
            )
        except Exception as e:
            logger.error("Failed to generate key metadata: %s", e)
            return None

    @staticmethod
    def _pem_to_der(pem_str: str) -> Optional[bytes]:
        lines = [line.strip() for line in pem_str.splitlines() if not line.startswith("-----")]
        try:
            return base64.b64decode("".join(lines))
        except Exception:
            return None

    SYSTEM_SHLIBS = {
        "libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1",
        "libresolv.so.2", "libutil.so.1", "libstdc++.so.6", "libgcc_s.so.1",
    }

    def _sanitize_existing_repodata(self) -> None:
        """
        Sanitize existing repodata before xbps-rindex -a:
        1. Promotes any previously stalled packages from stage.plist into index.plist.
        2. Strips core system shlibs (e.g. libstdc++.so.6) from non-base packages' shlib-provides,
           which prevents xbps-rindex from trapping new package updates in stage.plist.
        """
        repodata = self.binpkgs_dir / f"{self.arch}-repodata"
        if not repodata.is_file():
            return

        try:
            from publisher.validator import read_repodata_members, write_repodata_members, load_plist_safe
            members = read_repodata_members(repodata)
            if "index.plist" not in members:
                return
            index_data = load_plist_safe(members.get("index.plist", b""))
            stage_data = load_plist_safe(members.get("stage.plist", b"")) if "stage.plist" in members else {}
            if "index-meta.plist" not in members:
                meta_bytes = plistlib.dumps({"type": 0})
                modified = True
            else:
                meta_bytes = members.get("index-meta.plist")
                modified = False
            if stage_data:
                logger.info("Promoting %d staged packages from previous run into index.plist", len(stage_data))
                for pkg, val in stage_data.items():
                    index_data[pkg] = val
                modified = True

            # Sanitize bogus system shlib-provides from third-party app packages
            for pkgname, pkgentry in list(index_data.items()):
                if pkgname in ("glibc", "musl", "gcc-libs", "libstdc++", "libgcc"):
                    continue
                shlib_provides = pkgentry.get("shlib-provides")
                if isinstance(shlib_provides, list):
                    filtered = [s for s in shlib_provides if s not in self.SYSTEM_SHLIBS]
                    if len(filtered) != len(shlib_provides):
                        logger.info("Stripped system shlibs from %s shlib-provides: %s", pkgname, set(shlib_provides) - set(filtered))
                        if filtered:
                            pkgentry["shlib-provides"] = filtered
                        else:
                            del pkgentry["shlib-provides"]
                        modified = True

            if modified or "stage.plist" in members:
                new_members = {"index.plist": plistlib.dumps(index_data)}
                if meta_bytes:
                    new_members["index-meta.plist"] = meta_bytes
                write_repodata_members(repodata, new_members)
        except Exception as e:
            logger.warning("Could not sanitize existing repodata: %s", e)

    def _commit_staged_repodata(self) -> None:
        """
        If xbps-rindex -a created a stage.plist due to external repository shlib dependencies,
        promote those packages into index.plist and eliminate stage.plist so packages are not hidden.
        """
        repodata = self.binpkgs_dir / f"{self.arch}-repodata"
        if not repodata.is_file():
            return

        try:
            from publisher.validator import read_repodata_members, write_repodata_members, load_plist_safe
            members = read_repodata_members(repodata)
            if "stage.plist" not in members or "index.plist" not in members:
                return

            index_data = load_plist_safe(members.get("index.plist", b""))
            stage_data = load_plist_safe(members.get("stage.plist", b""))
            meta_bytes = members.get("index-meta.plist") or plistlib.dumps({"type": 0})

            if stage_data:
                logger.info("Committing %d packages from stage.plist into index.plist", len(stage_data))
                for pkg, val in stage_data.items():
                    index_data[pkg] = val

            new_members = {"index.plist": plistlib.dumps(index_data)}
            if meta_bytes:
                new_members["index-meta.plist"] = meta_bytes
            write_repodata_members(repodata, new_members)
        except Exception as e:
            logger.warning("Could not commit staged repodata: %s", e)
