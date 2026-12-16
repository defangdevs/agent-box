import argon2
import bcrypt
import fcntl
import json
import os
import secrets
import subprocess
import sys
import tempfile

# HASH_FILE / COOKIE_FILE / ENV_SUFFIX / CADDY are per-user constants the
# module template appends AFTER this file, together with the __main__ guard
# (see agent-box.nix.in). They are deliberately COMPILED INTO the store
# script, not read from env: it runs via sudo, so the caller must not be
# able to point the root-privileged writes at someone else's files.
AUTH_ENV_FILE = "/run/agent-box-web/env"
AUTH_ENV_LOCK = "/run/agent-box-web/password-change.lock"
SYSTEMCTL = "/run/current-system/sw/bin/systemctl"
NEW_HASH_ALGORITHM = "argon2id"


def fail(code, message):
    # Never include supplied passwords in output. The daemon logs only
    # the return code, but this also keeps direct invocations safe.
    sys.stderr.write("agent-box password helper: " + message + "\n")
    raise SystemExit(code)


def atomic_replace(path, data):
    """Atomically replace a root secret, preserving owner and mode."""
    directory = os.path.dirname(path)
    try:
        st = os.stat(path)
        uid, gid, mode = st.st_uid, st.st_gid, st.st_mode & 0o777
    except FileNotFoundError:
        uid, gid, mode = 0, 0, 0o600
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".password.")
    try:
        os.fchmod(fd, mode)
        os.fchown(fd, uid, gid)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def valid_password(password):
    return 16 <= len(password) <= 64 and not any(
        char in password for char in "\r\n"
    )


def password_matches(password, encoded):
    """Verify both legacy bcrypt and current Argon2id hashes."""
    if encoded.startswith(b"$argon2id$"):
        try:
            return argon2.PasswordHasher().verify(
                encoded.decode("ascii"), password
            )
        except argon2.exceptions.VerifyMismatchError:
            return False
        except (
            argon2.exceptions.InvalidHashError,
            argon2.exceptions.VerificationError,
            UnicodeError,
        ):
            fail(5, "could not validate current password")
    if encoded.startswith((b"$2a$", b"$2b$", b"$2y$")):
        try:
            return bcrypt.checkpw(password.encode("utf-8"), encoded)
        except (UnicodeError, ValueError):
            fail(5, "could not validate current password")
    fail(5, "unsupported current password hash")


def hash_password(password):
    """Use Caddy's recommended algorithm and parameter defaults."""
    try:
        proc = subprocess.run(
            [CADDY, "hash-password", "--algorithm", NEW_HASH_ALGORITHM],
            input=(password + "\n").encode("utf-8"),
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        encoded = proc.stdout.decode("ascii").strip()
    except (OSError, UnicodeError, subprocess.CalledProcessError):
        fail(5, "could not hash new password")
    if not encoded.startswith("$argon2id$"):
        fail(5, "password hash used an unexpected algorithm")
    return encoded


def update_auth_env(new_hash, new_cookie):
    """Replace this user's values in Caddy's runtime env."""
    replacements = {
        "WEB_PASSWORD_ALGORITHM_" + ENV_SUFFIX: NEW_HASH_ALGORITHM,
        "WEB_PASSWORD_HASH_" + ENV_SUFFIX: new_hash,
        "WEB_COOKIE_SECRET_" + ENV_SUFFIX: new_cookie,
    }
    try:
        with open(AUTH_ENV_FILE, "r", encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        # NOT fail(): SystemExit would escape main()'s handler, which knows
        # whether the new hash is already on disk and so whether this is exit
        # 5 (nothing replaced) or 6 (replaced; end the old sessions).
        raise OSError("could not read web authentication environment") from exc
    output = []
    seen = set()
    for line in lines:
        key = line.split("=", 1)[0]
        if key in replacements:
            output.append(key + "=" + replacements[key])
            seen.add(key)
        else:
            output.append(line)
    for key in sorted(set(replacements) - seen):
        output.append(key + "=" + replacements[key])
    atomic_replace(AUTH_ENV_FILE, ("\n".join(output) + "\n").encode("utf-8"))


def main():
    try:
        request = json.load(sys.stdin)
    except (UnicodeError, ValueError):
        fail(4, "invalid request")
    if not isinstance(request, dict) or set(request) != {"previous", "new"}:
        fail(4, "invalid request")
    previous = request["previous"]
    new = request["new"]
    if not isinstance(previous, str) or not isinstance(new, str):
        fail(4, "invalid request")
    if not valid_password(new) or new == previous:
        fail(4, "invalid new password")

    try:
        with open(HASH_FILE, "rb") as fh:
            current_hash = fh.read().strip()
        matches = password_matches(previous, current_hash)
    except OSError:
        fail(5, "could not validate current password")
    if not matches:
        fail(2, "current password is incorrect")

    new_hash = hash_password(new)
    new_cookie = secrets.token_hex(32)

    # Serialize password changes across users while updating the two
    # persistent secrets and their root-owned runtime projection.
    # Cookie auth bypasses basic auth after the first login, so rotating
    # the cookie secret signs out every browser.
    # Exit 6 (not 5) once the new hash is on disk: the password WAS replaced,
    # and the caller must end the sessions that rested on the old one.
    replaced = False
    try:
        lock_fd = os.open(AUTH_ENV_LOCK, os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock_fd, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            atomic_replace(HASH_FILE, (new_hash + "\n").encode("ascii"))
            replaced = True
            atomic_replace(COOKIE_FILE, (new_cookie + "\n").encode("ascii"))
            update_auth_env(new_hash, new_cookie)

            # systemd re-reads EnvironmentFile for ExecReload, so the
            # running listener adopts the new credentials without a
            # restart or dropping the in-flight settings response.
            subprocess.run(
                [SYSTEMCTL, "reload", "caddy.service"],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
    except (OSError, subprocess.CalledProcessError):
        fail(6 if replaced else 5,
             "password saved but web authentication reload failed"
             if replaced else "could not save the new password")

