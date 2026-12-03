"""Google / Antigravity CLI management and isolated sign-in via the official `agy` binary.

ClaudeBar never stores or uses any Google OAuth client ID or client secret, never
reads or transmits OAuth access/refresh tokens, and never touches credentials
belonging to other applications (such as T3 Code, the user's global `~/.gemini`,
or the shared OS keyring).

Signing in from Settings runs Google's official `agy` binary (`agy acp --login`)
against ClaudeBar's own isolated profile home (`%LOCALAPPDATA%\\ClaudeBar\\antigravity`
on Windows, `~/.local/share/claudebar/antigravity` on Linux), storing auth under
`<profile>/.gemini/antigravity-cli/`. Quota reads invoke `agy usage --json` directly
against that same isolated home so `agy` handles all authentication, token renewal,
and Google API communication internally.
"""

import hashlib
import json
import logging
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

import config as _config
import http_json

logger = logging.getLogger("claudebar")

# First Antigravity CLI release with the official read-only `agy usage --json` subcommand.
MIN_AGY_USAGE_VERSION = (1, 5, 22)
MIN_AGY_USAGE_VERSION_STR = "1.5.22"

# Official Antigravity CLI release manifest (SHA-512 verified on download).
ANTIGRAVITY_CLI_MANIFEST_BASE = (
    "https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
)
_ANTIGRAVITY_RELEASE_PREFIX = "https://storage.googleapis.com/antigravity-public/antigravity-cli/"
_CODE_REDIRECT_URI = "https://antigravity.google/oauth-callback"
_AUTH_URL_RE = re.compile(r"https://accounts\.google\.com/o/oauth2/(?:v2/)?auth\S+")
_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

# Environment variables stripped before launching `agy` so external API keys,
# GCP project overrides, or the user's real HOME never hijack ClaudeBar's profile.
_STRIPPED_ENV_KEYS = frozenset({
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_CLOUD_QUOTA_PROJECT",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GCLOUD_PROJECT",
    "CLOUDSDK_CORE_PROJECT",
    "AGY_ACP_CCPA_PROJECT",
    "AGY_ACP_ENABLE_OAUTH",
    "GEMINI_HOME",
    "AGY_ACP_FORCE_FILE_STORAGE",
    "AGY_CLI_DISABLE_AUTO_UPDATE",
    "BROWSER",
    "PYTHONUNBUFFERED",
    "ELECTRON_RUN_AS_NODE",
    "CHROME_CRASHPAD_PIPE_NAME",
    "HOME",
    "USERPROFILE",
    "HOMEDRIVE",
    "HOMEPATH",
})

_LINUX_CA_BUNDLES = (
    "/etc/ssl/certs/ca-bundle.crt",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
)

# Cache `agy --version` per (canonical_path, size, mtime_ns) so refreshes do not re-probe.
_version_cache: dict[tuple[str, int, int], tuple[int, int, int]] = {}
_version_lock = threading.Lock()


def reset_version_cache() -> None:
    """Clear cached `agy --version` lookups (for tests or after upgrading `agy`)."""
    with _version_lock:
        _version_cache.clear()


def get_antigravity_profile_dir() -> Path:
    """ClaudeBar's own isolated Antigravity profile home directory."""
    base = _config.get_data_dir() if hasattr(_config, "get_data_dir") else _config.get_config_dir()
    return base / "antigravity"


def get_claudebar_token_path(profile_dir: Optional[Path] = None) -> Path:
    """Sign-in marker written by `agy` inside ClaudeBar's isolated profile."""
    prof = Path(profile_dir) if profile_dir is not None else get_antigravity_profile_dir()
    return prof / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def _get_legacy_token_path(profile_dir: Optional[Path] = None) -> Path:
    """Legacy v1.10.0-v1.10.1 ClaudeBar profile path (`antigravity-acp/`)."""
    prof = Path(profile_dir) if profile_dir is not None else get_antigravity_profile_dir()
    return prof / "antigravity-acp" / "antigravity-oauth-token"


def get_managed_agy_path() -> Path:
    """Where ClaudeBar stores a downloaded `agy` executable if the user has none."""
    name = "agy.exe" if sys.platform == "win32" else "antigravity"
    return get_antigravity_profile_dir() / "bin" / name


def _chmod_private_dir(path: Path) -> None:
    if sys.platform != "win32":
        try:
            path.chmod(0o700)
        except OSError:
            pass


def _chmod_private_file(path: Path) -> None:
    if sys.platform != "win32":
        try:
            path.chmod(0o600)
        except OSError:
            pass


def migrate_legacy_profile(profile_dir: Optional[Path] = None) -> bool:
    """Move ClaudeBar's own v1.10.x sign-in file into `.gemini/antigravity-cli/`.

    Strictly operates inside ClaudeBar's own isolated profile directory so existing
    ClaudeBar users do not have to sign in again after upgrading to `agy usage`.
    Never reads or copies credentials from any other application.
    """
    new_path = get_claudebar_token_path(profile_dir)
    if new_path.is_file():
        return False
    legacy_path = _get_legacy_token_path(profile_dir)
    if not legacy_path.is_file():
        return False
    try:
        prof = new_path.parent.parent.parent
        gemini_dir = new_path.parent.parent
        cli_dir = new_path.parent
        cli_dir.mkdir(parents=True, exist_ok=True)
        for directory in (prof, gemini_dir, cli_dir):
            _chmod_private_dir(directory)
        os.replace(legacy_path, new_path)
        _chmod_private_file(new_path)
        logger.info("Migrated ClaudeBar Antigravity profile to .gemini/antigravity-cli")
        return True
    except OSError as exc:
        logger.warning("Could not migrate ClaudeBar Antigravity profile: %s", type(exc).__name__)
        return False


def _read_display_email(path: Path) -> Optional[str]:
    """Read only the display email label from ClaudeBar's profile file (never tokens)."""
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    email = data.get("id_token_email")
    return email.strip() if isinstance(email, str) and email.strip() else None


def has_claudebar_profile_token(profile_dir: Optional[Path] = None) -> bool:
    """Whether ClaudeBar owns a signed-in Antigravity profile."""
    migrate_legacy_profile(profile_dir)
    path = get_claudebar_token_path(profile_dir)
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def claudebar_account_status(
    profile_dir: Optional[Path] = None,
) -> tuple[bool, Optional[str], Optional[str]]:
    """Return (signed_in, email, source) for Settings display."""
    if not has_claudebar_profile_token(profile_dir):
        return False, None, None
    email = _read_display_email(get_claudebar_token_path(profile_dir))
    return True, email, "claudebar"


def sign_out_claudebar_profile(profile_dir: Optional[Path] = None) -> bool:
    """Delete ClaudeBar's own Antigravity profile sign-in file. Returns True if removed."""
    removed = False
    for path in (get_claudebar_token_path(profile_dir), _get_legacy_token_path(profile_dir)):
        try:
            if path.is_file():
                path.unlink()
                removed = True
        except OSError as exc:
            logger.warning("Could not remove Antigravity sign-in file: %s", type(exc).__name__)
    return removed


def parse_agy_version(text: str) -> Optional[tuple[int, int, int]]:
    """Parse a semantic version like `1.5.23` or `v1.5.23` from `agy --version` output."""
    if not text or not isinstance(text, str):
        return None
    m = _VERSION_RE.search(text)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def get_agy_version(path: Path, timeout: float = 10.0) -> Optional[tuple[int, int, int]]:
    """Return the parsed `(major, minor, patch)` version of an `agy` binary, or None."""
    try:
        resolved = path.resolve()
        st = resolved.stat()
    except OSError:
        return None
    cache_key = (
        str(resolved).lower() if sys.platform == "win32" else str(resolved),
        st.st_size,
        st.st_mtime_ns,
    )
    with _version_lock:
        hit = _version_cache.get(cache_key)
        if hit is not None:
            return hit

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    env = dict(os.environ)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    try:
        res = subprocess.run(
            [str(resolved), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    ver = parse_agy_version(res.stdout) or parse_agy_version(res.stderr)
    if ver is not None:
        with _version_lock:
            _version_cache[cache_key] = ver
    return ver


def supports_usage_command(path: Path) -> bool:
    """Whether `path` is `agy >= 1.5.22`, which ships the official `agy usage` subcommand."""
    ver = get_agy_version(path)
    return ver is not None and ver >= MIN_AGY_USAGE_VERSION


def _is_runnable_binary(path: Path) -> bool:
    return path.is_file() and (sys.platform == "win32" or os.access(path, os.X_OK))


def _candidate_agy_paths() -> list[Path]:
    """Return distinct installed `agy` executables in discovery order."""
    raw: list[Path] = []
    for candidate in ("agy", "antigravity"):
        found = shutil.which(candidate)
        if found:
            raw.append(Path(found))
    if sys.platform == "win32":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            raw.append(Path(local_app) / "agy" / "bin" / "agy.exe")
    else:
        home = Path.home()
        raw.extend((
            home / ".local" / "bin" / "agy",
            home / ".local" / "bin" / "antigravity",
            home / ".agy" / "bin" / "agy",
            home / ".antigravity" / "bin" / "antigravity",
        ))
    raw.append(get_managed_agy_path())

    seen: set[str] = set()
    result: list[Path] = []
    for path in raw:
        if not _is_runnable_binary(path):
            continue
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        if sys.platform == "win32":
            key = key.lower()
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def find_agy_executable(require_usage: bool = False) -> Optional[Path]:
    """Locate Google's official `agy` CLI binary, preferring `>= 1.5.22` when multiple exist."""
    candidates = _candidate_agy_paths()
    if not candidates:
        return None
    if len(candidates) == 1 and not require_usage:
        return candidates[0]
    for path in candidates:
        if supports_usage_command(path):
            return path
    return None if require_usage else candidates[0]


def is_managed_agy_path(path: Path) -> bool:
    """Whether `path` points to ClaudeBar's own downloaded `agy` binary."""
    try:
        a = str(path.resolve())
        b = str(get_managed_agy_path().resolve())
    except OSError:
        a, b = str(path), str(get_managed_agy_path())
    return a.lower() == b.lower() if sys.platform == "win32" else a == b


def _cli_target() -> Optional[tuple[str, str, str, bool]]:
    """Return (manifest_target, folder, file_name, is_tar_gz) for this machine, or None."""
    machine = platform.machine().lower()
    if machine in ("amd64", "x86_64"):
        manifest_arch, folder_arch, file_arch = "amd64", "x64", "x64"
    elif machine in ("arm64", "aarch64"):
        manifest_arch, folder_arch, file_arch = "arm64", "arm", "arm64"
    else:
        return None
    if sys.platform == "win32":
        return (
            f"windows_{manifest_arch}",
            f"windows-{folder_arch}",
            f"cli_windows_{file_arch}.exe",
            False,
        )
    if sys.platform.startswith("linux"):
        return (
            f"linux_{manifest_arch}",
            f"linux-{folder_arch}",
            f"cli_linux_{file_arch}.tar.gz",
            True,
        )
    return None


def _extract_tar_binary(archive_path: Path, dest: Path) -> None:
    """Extract the `antigravity` executable from a verified `.tar.gz` into `dest`."""
    bin_tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.bin.tmp")
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            member = next(
                (
                    m for m in tf.getmembers()
                    if m.isfile() and Path(m.name).name in ("antigravity", "agy")
                ),
                None,
            )
            if member is None:
                raise RuntimeError("Downloaded Antigravity archive contained no executable")
            src = tf.extractfile(member)
            if src is None:
                raise RuntimeError("Could not read executable from Antigravity archive")
            with src, open(bin_tmp, "wb") as out:
                shutil.copyfileobj(src, out, length=256 * 1024)
                out.flush()
                os.fsync(out.fileno())
        os.chmod(bin_tmp, 0o755)
        os.replace(bin_tmp, dest)
    except Exception:
        try:
            bin_tmp.unlink()
        except OSError:
            pass
        raise


def install_agy_executable(
    on_progress: Optional[Callable[[str], None]] = None,
) -> Path:
    """Download and SHA-512 verify the official `agy` binary into ClaudeBar's profile."""
    target = _cli_target()
    if target is None:
        raise RuntimeError("Automatic Antigravity CLI download is only supported on Windows and Linux x64/arm64")
    manifest_target, folder, file_name, is_tar_gz = target
    if on_progress:
        on_progress("Checking latest Antigravity release...")
    manifest_url = f"{ANTIGRAVITY_CLI_MANIFEST_BASE}/{manifest_target}.json"
    manifest = http_json.request_json(
        manifest_url, {"User-Agent": "ClaudeBar"}, timeout=20, follow_redirects=True
    )
    version = str(manifest.get("version") or "").strip()
    url = str(manifest.get("url") or "").strip()
    expected_sha512 = str(manifest.get("sha512") or "").strip().lower()
    if (
        not re.fullmatch(r"\d+\.\d+\.\d+", version)
        or not re.fullmatch(r"[0-9a-f]{128}", expected_sha512)
        or not url.startswith(f"{_ANTIGRAVITY_RELEASE_PREFIX}{version}-")
    ):
        raise RuntimeError("Antigravity release manifest failed validation")
    suffix = url[len(f"{_ANTIGRAVITY_RELEASE_PREFIX}{version}-"):]
    expected_tail = f"{folder}/{file_name}"
    if not re.fullmatch(rf"\d+/{re.escape(expected_tail)}", suffix):
        raise RuntimeError("Antigravity release URL failed validation")

    if on_progress:
        on_progress(f"Downloading Antigravity v{version}...")
    dest = get_managed_agy_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    dl_tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{threading.get_ident()}.dl.tmp")
    req = urllib.request.Request(url, headers={"User-Agent": "ClaudeBar"})
    hasher = hashlib.sha512()
    try:
        with urllib.request.urlopen(req, timeout=300) as resp, open(dl_tmp, "wb") as out:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())
        if hasher.hexdigest().lower() != expected_sha512:
            raise RuntimeError("Downloaded Antigravity binary failed SHA-512 verification")
        if is_tar_gz:
            if on_progress:
                on_progress(f"Extracting Antigravity v{version}...")
            _extract_tar_binary(dl_tmp, dest)
        else:
            os.replace(dl_tmp, dest)
        reset_version_cache()
    finally:
        try:
            if dl_tmp.exists():
                dl_tmp.unlink()
        except OSError:
            pass
    return dest


def _resolve_linux_ca_bundle(base_env: dict[str, str]) -> Optional[str]:
    candidates = []
    nix_ca = base_env.get("NIX_SSL_CERT_FILE", "").strip()
    if nix_ca:
        candidates.append(nix_ca)
    candidates.extend(_LINUX_CA_BUNDLES)
    for candidate in candidates:
        p = Path(candidate)
        if p.is_absolute() and p.is_file():
            return candidate
    return None


def agy_env(profile_dir: Path) -> dict[str, str]:
    """Isolated environment for official `agy` CLI invocations (`agy usage`, `agy acp --login`).

    Points `HOME` (and Windows `USERPROFILE`/`HOMEDRIVE`/`HOMEPATH`) at ClaudeBar's
    own profile directory and forces file storage so `agy` operates exclusively on
    `<profile>/.gemini/antigravity-cli` without touching global `~/.gemini` or the
    shared OS keyring.
    """
    prof_str = str(Path(profile_dir).resolve())
    env = {k: v for k, v in os.environ.items() if k.upper() not in _STRIPPED_ENV_KEYS}
    env["HOME"] = prof_str
    if sys.platform == "win32":
        env["USERPROFILE"] = prof_str
        drive, tail = os.path.splitdrive(prof_str)
        if drive:
            env["HOMEDRIVE"] = drive
            env["HOMEPATH"] = tail or "\\"
    elif sys.platform.startswith("linux"):
        if "SSL_CERT_FILE" not in env and "SSL_CERT_DIR" not in env:
            ca = _resolve_linux_ca_bundle(os.environ)
            if ca:
                env["SSL_CERT_FILE"] = ca
    env["SSH_CONNECTION"] = os.environ.get("SSH_CONNECTION") or "127.0.0.1 0 127.0.0.1 0"
    env["AGY_ACP_FORCE_FILE_STORAGE"] = "1"
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def validate_authorization_url(url: str) -> Optional[str]:
    """Validate a Google OAuth URL emitted by `agy acp --login`."""
    if not url or len(url) > 16_384 or any(ch.isspace() for ch in url):
        return None
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc != "accounts.google.com":
        return None
    if parsed.path not in ("/o/oauth2/auth", "/o/oauth2/v2/auth"):
        return None
    params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if params.get("response_type") != ["code"]:
        return None
    redirect = params.get("redirect_uri")
    if not redirect or len(redirect) != 1:
        return None
    if redirect[0] != _CODE_REDIRECT_URI and not re.fullmatch(
        r"http://127\.0\.0\.1:[1-9][0-9]{0,4}/", redirect[0]
    ):
        return None
    return url


def normalize_login_code(raw: str) -> Optional[str]:
    """Validate a pasted Antigravity login code or callback URL."""
    value = (raw or "").strip()
    if not value or any(ch in value for ch in ("\r", "\n")):
        return None
    if re.fullmatch(r"[\w./~+=%-]{1,2048}", value):
        return value
    parsed = urllib.parse.urlsplit(value)
    if (
        parsed.scheme == "https"
        and parsed.netloc == "antigravity.google"
        and parsed.path == "/oauth-callback"
    ):
        codes = urllib.parse.parse_qs(parsed.query).get("code")
        if codes and len(codes) == 1 and codes[0]:
            return value
    return None


class AntigravityLoginSession:
    """Manages one interactive `agy acp --login` subprocess for ClaudeBar Settings."""

    def __init__(self, agy_path: Path, profile_dir: Optional[Path] = None):
        self.agy_path = Path(agy_path)
        self.profile_dir = Path(profile_dir or get_antigravity_profile_dir())
        self._proc: Optional[subprocess.Popen] = None
        self._url_queue: queue.Queue[Optional[str]] = queue.Queue()
        self._auth_url: Optional[str] = None
        self._output_tail: list[str] = []
        self._closed = False

    def start(self, timeout: float = 30.0) -> str:
        """Spawn `agy acp --login` targeting `.gemini/antigravity-cli` and wait for its URL."""
        gemini_dir = self.profile_dir / ".gemini"
        cli_dir = gemini_dir / "antigravity-cli"
        cli_dir.mkdir(parents=True, exist_ok=True)
        for directory in (self.profile_dir, gemini_dir, cli_dir):
            _chmod_private_dir(directory)
        (cli_dir / "settings.json").write_text(
            json.dumps({"auth": {"type": "oauth-personal"}}) + "\n", encoding="utf-8"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        self._proc = subprocess.Popen(
            [
                str(self.agy_path),
                "acp",
                "--gemini-dir",
                str(gemini_dir),
                "--app-data-dir",
                "antigravity-cli",
                "--disable-telemetry",
                "--login",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=agy_env(self.profile_dir),
            creationflags=creationflags,
        )
        threading.Thread(target=self._read_output, daemon=True).start()
        try:
            url = self._url_queue.get(timeout=timeout)
        except queue.Empty:
            self.cancel()
            raise RuntimeError("Timed out waiting for Google sign-in URL")
        if not url:
            self.cancel()
            raise RuntimeError("Antigravity exited before providing a sign-in URL")
        self._auth_url = url
        return url

    def _read_output(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            self._url_queue.put(None)
            return
        sent = False
        try:
            for line in proc.stdout:
                stripped = line.strip()
                if stripped and not any(k in stripped.lower() for k in ("access_token", "refresh_token", "id_token")):
                    self._output_tail.append(stripped[:200])
                    if len(self._output_tail) > 20:
                        del self._output_tail[0]
                m = _AUTH_URL_RE.search(line)
                if m and not sent:
                    valid = validate_authorization_url(m.group(0))
                    if valid:
                        sent = True
                        self._url_queue.put(valid)
        except Exception:
            pass
        finally:
            if not sent:
                self._url_queue.put(None)

    def submit_code(self, code_or_url: str, timeout: float = 60.0) -> Optional[str]:
        """Send the pasted code/URL to `agy` and wait for it to finish sign-in.

        Returns the display email if present in the saved profile, or None.
        """
        normalized = normalize_login_code(code_or_url)
        if not normalized:
            raise ValueError("Paste the code from the Google callback page, or its full URL")
        proc = self._proc
        if (
            self._closed
            or proc is None
            or proc.stdin is None
            or getattr(proc.stdin, "closed", False)
            or proc.poll() is not None
        ):
            self.cancel()
            raise RuntimeError("Sign-in session ended. Click Sign in to Google again.")
        try:
            proc.stdin.write(normalized + "\n")
            proc.stdin.flush()
            proc.stdin.close()
        except (OSError, ValueError) as exc:
            self.cancel()
            raise RuntimeError("Sign-in session ended. Click Sign in to Google again.") from exc

        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.cancel()
            raise RuntimeError("Timed out waiting for Google to finish sign-in")
        finally:
            self._closed = True

        if exit_code != 0:
            joined = " ".join(self._output_tail).lower()
            if "invalid_grant" in joined:
                raise RuntimeError("Code expired or did not match this sign-in. Click Sign in to Google again.")
            raise RuntimeError(f"Google sign-in failed (exit code {exit_code}). Click Sign in to Google again.")

        token_path = get_claudebar_token_path(self.profile_dir)
        if not token_path.is_file() or token_path.stat().st_size == 0:
            raise RuntimeError("Sign-in finished but no profile was saved")
        _chmod_private_file(token_path)

        # Clean up any legacy v1.10.x token file so changing accounts never leaves stale auth behind.
        legacy = _get_legacy_token_path(self.profile_dir)
        if legacy.is_file():
            try:
                legacy.unlink()
            except OSError:
                pass
        return _read_display_email(token_path)

    def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
