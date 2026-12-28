# Box OIDC issuer (workload identity for cloud access).
#
# The root secret broker holds ONE ES256 (P-256) signing key per box and
# mints short-lived identity tokens for a single `exec` job. The agent never
# reads the key and never sees the token except inside that job's own
# environment (AGENT_BOX_OIDC_TOKEN), where the job engine redacts it from
# captured output like any other secret value. A cloud (AWS, Azure, GCP)
# trusts this issuer once and then maps `iss` + `aud` + `sub` to a role.
#
# `sub` is built here, from the kernel-checked peer uid's user name and a
# validated profile name - never from a request field. The user is the hard
# part of the identity: sessions of one Linux user share authority (see the
# Users-vs-Sessions wiki page), so the profile is a label inside that user.
#
# Spliced into secret-broker.py after secret-jobs.py; reuses SecretError and
# the helpers of secret-protocol.py, and needs `cryptography`.
import base64
import contextlib
import fcntl
import json
import os
import re
import stat
import tempfile
import threading
import time
import urllib.parse
import uuid

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

OIDC_ALG = "ES256"


OIDC_MAX_FILE = 262144


def read_small_file(path, limit=OIDC_MAX_FILE):
    """Text of a regular file of at most `limit` bytes; None when absent.

    Several of these files are written by the agent user (the custom-domain
    snippet, the passkey list) and read by a ROOT process in its single request
    loop, so a FIFO, a symlink or a huge file must never block or exhaust it:
    O_NONBLOCK | O_NOFOLLOW, fstat must say regular file, and the read is
    bounded. Raises SecretError for anything else that is not readable."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SecretError("unreadable file") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SecretError("not a regular file")
        data = os.read(fd, limit + 1)
    except OSError as exc:
        raise SecretError("unreadable file") from exc
    finally:
        os.close(fd)
    if len(data) > limit:
        raise SecretError("file too large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SecretError("file is not text") from exc


def _b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_b64u(value):
    return _b64u(value.to_bytes(32, "big"))


def load_oidc_key(path):
    """The box's signing key, created on first use (0600, atomic, race-safe
    like load_root_key). PKCS8 PEM, P-256 only."""
    def read():
        with open(path, "rb") as handle:
            key = serialization.load_pem_private_key(handle.read(), password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey) or key.curve.name != "secp256r1":
            raise SecretError("oidc key is not P-256")
        return key
    try:
        return read()
    except FileNotFoundError:
        pass
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption())
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    _fsync_dir(directory)
    return read()


def public_jwk(key):
    numbers = key.public_key().public_numbers()
    jwk = {"kty": "EC", "crv": "P-256", "x": _int_b64u(numbers.x), "y": _int_b64u(numbers.y)}
    # RFC 7638 thumbprint: required members, lexicographic order, no spaces.
    canonical = json.dumps(jwk, sort_keys=True, separators=(",", ":")).encode("ascii")
    digest = hashes.Hash(hashes.SHA256())
    digest.update(canonical)
    return {**jwk, "kid": _b64u(digest.finalize()), "use": "sig", "alg": OIDC_ALG}


def discovery_document(issuer):
    return {
        "issuer": issuer,
        "jwks_uri": issuer + "/.well-known/jwks.json",
        "response_types_supported": ["id_token"],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": [OIDC_ALG],
        "claims_supported": ["iss", "sub", "aud", "iat", "nbf", "exp", "jti", "box", "user", "profile"],
    }


def _write_public(directory, name, document):
    os.makedirs(directory, mode=0o755, exist_ok=True)
    tmp = os.path.join(directory, f".{name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as handle:
        json.dump(document, handle, sort_keys=True)
    os.rename(tmp, os.path.join(directory, name))


class OidcIssuer:
    def __init__(self, issuer, key, public_dir=None, pin_path=None):
        issuer = issuer.rstrip("/")
        parsed = urllib.parse.urlsplit(issuer)
        if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
            raise SecretError("oidc issuer must be an https URL")
        self.issuer = issuer
        self.pin_path = pin_path
        self.host = parsed.hostname
        self.key = key
        self.jwk = public_jwk(key)
        self.public_dir = public_dir
        self._publish()

    def subject(self, user, profile):
        q = urllib.parse.quote
        return f"box:{q(self.host, safe='')}:user:{q(user, safe='')}:profile:{q(profile, safe='')}"

    def _publish(self):
        if self.public_dir:
            # Static, public by design: caddy serves these; no code runs per request.
            _write_public(self.public_dir, "jwks.json", {"keys": [self.jwk]})
            _write_public(self.public_dir, "openid-configuration.json", discovery_document(self.issuer))

    def _ensure_pin(self):
        """The first token pins this issuer for the whole box. Brokers of
        several users share the pin and the public files, so deciding the pin
        and publishing the matching discovery document happen under one lock,
        and the pin is read back: a broker that lost the race refuses to sign
        for an issuer that is not the pinned one."""
        if not self.pin_path:
            return
        pinned = read_pin(self.pin_path)
        if pinned == self.issuer:
            return
        if pinned is not None:
            raise SecretError("oidc issuer changed since the first token; restart the broker")
        directory = os.path.dirname(self.pin_path) or "."
        os.makedirs(directory, mode=0o755, exist_ok=True)
        lock = os.open(self.pin_path + ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if read_pin(self.pin_path) is None:
                write_pin(self.pin_path, self.issuer)
            if read_pin(self.pin_path) != self.issuer:
                raise SecretError("oidc issuer changed since the first token; restart the broker")
            self._publish()
        finally:
            os.close(lock)

    def mint(self, user, profile, audience, ttl=None, now=None, extra=None):
        self._ensure_pin()
        ttl = OIDC_DEFAULT_TTL if ttl is None else ttl
        now = int(time.time() if now is None else now)
        header = {"alg": OIDC_ALG, "typ": "JWT", "kid": self.jwk["kid"]}
        claims = {"iss": self.issuer, "sub": self.subject(user, profile), "aud": audience,
                  "iat": now, "nbf": now, "exp": now + ttl, "jti": str(uuid.uuid4()),
                  "box": self.host, "user": user, "profile": profile, **(extra or {})}
        signing_input = (_b64u(json.dumps(header, separators=(",", ":")).encode())
                         + "." + _b64u(json.dumps(claims, separators=(",", ":")).encode()))
        r, s = decode_dss_signature(self.key.sign(signing_input.encode("ascii"),
                                                  ec.ECDSA(hashes.SHA256())))
        return signing_input + "." + _b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


# ---- Targets: what a caller may ask a token FOR ---------------------------
# The caller names a target; the audience, the cloud parameters and the
# environment the job sees all come from the box's declared configuration.
# A caller can neither pick an audience nor an env var name.
TARGET_NAME_RE = re.compile(r"^(aws|azure|gcp):[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
# Per cloud: the default audience, the parameters a target must carry
# (name -> validating regex) and the opt-in env names for the raw token.
CLOUDS = {
    "aws": {"audience": "sts.amazonaws.com",
            "params": {"roleArn": re.compile(r"^arn:aws[a-z-]*:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]{1,512}\Z")},
            "token_env": ()},
    "azure": {"audience": "api://AzureADTokenExchange",
              "params": {"clientId": re.compile(r"^[0-9a-fA-F-]{36}\Z"),
                         "tenantId": re.compile(r"^[0-9a-fA-F-]{36}\Z")},
              "token_env": ("ARM_OIDC_TOKEN",)},
    "gcp": {"audience": None,
            "params": {"audience": re.compile(r"^//iam\.googleapis\.com/projects/[0-9]+/locations/global/workloadIdentityPools/[A-Za-z0-9-]+/providers/[A-Za-z0-9-]+\Z"),
                       "serviceAccount": re.compile(r"^[A-Za-z0-9-]+@[A-Za-z0-9-]+\.iam\.gserviceaccount\.com\Z")},
            "token_env": ()},
}
OIDC_TARGET_KEYS = {"profiles", "cloud", "ttlSeconds", "windowSeconds", "deliverEnv", "audience",
                    "roleArn", "clientId", "tenantId", "serviceAccount"}


def validate_target(name, spec):
    """Return the normalised target or raise SecretError (never partly valid)."""
    if not isinstance(name, str) or not TARGET_NAME_RE.match(name) or not isinstance(spec, dict):
        raise SecretError("invalid oidc target")
    cloud = name.split(":", 1)[0]
    if spec.get("cloud", cloud) != cloud or set(spec) - OIDC_TARGET_KEYS:
        raise SecretError("invalid oidc target")
    kind = CLOUDS[cloud]
    out = {"cloud": cloud, "name": name}
    audience = spec.get("audience") if cloud == "gcp" else kind["audience"]
    if cloud != "gcp" and "audience" in spec:
        raise SecretError("invalid oidc target")
    for param, rx in kind["params"].items():
        value = spec.get(param)
        if param == "audience":
            value = audience
        if not isinstance(value, str) or not rx.match(value):
            raise SecretError("invalid oidc target")
        out[param] = value
    out["audience"] = audience or out["audience"]
    for key, low, high, default in (("ttlSeconds", 60, OIDC_MAX_TTL, OIDC_DEFAULT_TTL),
                                    ("windowSeconds", 0, OIDC_MAX_WINDOW, OIDC_DEFAULT_WINDOW)):
        value = spec.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            raise SecretError("invalid oidc target")
        out[key] = value
    profiles = spec.get("profiles")
    if profiles is not None:
        # Which profiles may ask for this target; absent means any profile.
        if (not isinstance(profiles, list) or not profiles or len(profiles) > 32
                or not all(isinstance(x, str) and PROFILE_NAME_RE.match(x) for x in profiles)):
            raise SecretError("invalid oidc target")
        out["profiles"] = sorted(set(profiles))
    deliver = spec.get("deliverEnv", False)
    if not isinstance(deliver, bool):
        raise SecretError("invalid oidc target")
    out["deliverEnv"] = deliver
    return out


def load_targets(path):
    """The declared targets, {} when no file. A bad file stops the broker."""
    if not path:
        return {}
    try:
        text = read_small_file(path)
        if text is None:
            return {}
        doc = json.loads(text)
    except (SecretError, ValueError) as exc:
        raise SecretError("oidc targets unreadable") from exc
    items = doc.get("targets") if isinstance(doc, dict) else None
    if not isinstance(items, dict):
        raise SecretError("oidc targets unreadable")
    return {name: validate_target(name, spec) for name, spec in items.items()}


def gcp_credential_config(target, token_path):
    return {"type": "external_account", "audience": target["audience"],
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "token_url": "https://sts.googleapis.com/v1/token",
            "service_account_impersonation_url": (
                "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                + target["serviceAccount"] + ":generateAccessToken"),
            "credential_source": {"file": token_path}}


def target_env(target, token_path, session, config_path=None, token=None):
    """The env a job gets for a target: the cloud SDKs' own variables, pointing
    at the token FILE. The raw token goes into an env var only for a target
    that opts in (deliverEnv)."""
    cloud = target["cloud"]
    env = {}
    if cloud == "aws":
        env.update({"AWS_WEB_IDENTITY_TOKEN_FILE": token_path,
                    "AWS_ROLE_ARN": target["roleArn"],
                    "AWS_ROLE_SESSION_NAME": session})
    elif cloud == "azure":
        env.update({"AZURE_FEDERATED_TOKEN_FILE": token_path,
                    "AZURE_CLIENT_ID": target["clientId"],
                    "AZURE_TENANT_ID": target["tenantId"]})
    else:
        env["GOOGLE_APPLICATION_CREDENTIALS"] = config_path
        # gcloud's own login does not read ADC: point it at the same file, so
        # it neither fails on a fresh config nor runs as an existing login.
        env["CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE"] = config_path
    if target["deliverEnv"]:
        env[OIDC_TOKEN_ENV] = token
        for name in CLOUDS[cloud]["token_env"]:
            env[name] = token
    return env


def make_oidc_job_dir(run_dir):
    """A fresh directory on the broker's tmpfs, owned by the broker (root) and
    only traversable (0711): the job reads the files it is told about but
    cannot add entries, so removing the files and the directory always works."""
    os.makedirs(run_dir, mode=0o711, exist_ok=True)
    path = tempfile.mkdtemp(prefix="job-", dir=run_dir)
    os.chmod(path, 0o711)  # NOSONAR - reviewed: execute-only for others; the files inside are 0400 to one uid
    return path


def write_private_file(path, text, uid):
    """Create-exclusive, 0400, owned by the job's user, fsynced content."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
    with os.fdopen(fd, "w") as handle:
        handle.write(text)
    if os.getuid() == 0:
        os.chown(path, uid, -1)


def remove_oidc_job_dir(path):
    with contextlib.suppress(OSError):
        for name in os.listdir(path):
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(path, name))
        os.rmdir(path)


# ---- Presence: a WebAuthn tap gates the mint --------------------------------
# The ROOT broker verifies the assertion itself; the browser and the settings
# daemon only relay it, so a relay can deny or delay but never approve. One tap
# opens a window for (this user, one target); inside it the broker mints
# without asking again. The challenge is bound to the request, so a tap cannot
# be replayed for another target or another approval.
#
# MVP: the keys that count are this user's web sign-in passkeys. That file is
# owned by the user the agent sessions run as, so a session could add a key to
# it; see docs for the root-owned list that replaces this.
OIDC_APPROVAL_WAIT = 120
OIDC_MAX_PENDING = 8
_B64U_RE = re.compile(r"^[A-Za-z0-9_-]*\Z")
_LOCAL_ORIGIN_RE = re.compile(r"^http://localhost(:[0-9]{1,5})?\Z")


def _unb64u(text, limit=8192):
    if not isinstance(text, str) or len(text) > limit or not _B64U_RE.match(text):
        raise SecretError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, TypeError) as exc:  # binascii.Error is a ValueError
        raise SecretError("not base64url") from exc


def load_web_passkeys(path):
    """[{id, spki, rp_id}] from the settings daemon's passkey store. Read on
    every use, never cached: a removed passkey must stop counting at once."""
    try:
        text = read_small_file(path)
        if text is None:
            return []
        items = json.loads(text)["credentials"]
    except (SecretError, ValueError, KeyError, TypeError, RecursionError) as exc:
        raise SecretError("passkey list unreadable") from exc
    out = []
    for item in items if isinstance(items, list) else []:
        try:
            if all(isinstance(item.get(k), str) for k in ("id", "spki", "rp_id")):
                out.append({"id": item["id"], "spki": _unb64u(item["spki"]),
                            "rp_id": item["rp_id"]})
        except (SecretError, AttributeError):
            continue
    return out


def approval_challenge(approval_id, nonce, issuer, user, profile, target):
    material = {"v": 1, "id": approval_id, "nonce": nonce, "iss": issuer, "user": user,
                "profile": profile, "target": target["name"], "aud": target["audience"],
                "window": target["windowSeconds"]}
    blob = json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    digest = hashes.Hash(hashes.SHA256())
    digest.update(blob)
    return digest.finalize()


def verify_assertion(key, challenge, answer, last_counts):
    """Raise SecretError unless `answer` is a fresh user-verified assertion over
    `challenge` by `key`. Returns the new signature counter."""
    try:
        auth = _unb64u(answer.get("authenticator_data"))
        client_raw = _unb64u(answer.get("client_data_json"))
        signature = _unb64u(answer.get("signature"), 256)
        client = json.loads(client_raw.decode("utf-8"))
    except (ValueError, AttributeError, UnicodeDecodeError) as exc:
        raise SecretError("malformed assertion") from exc
    if not isinstance(client, dict) or client.get("type") != "webauthn.get":
        raise SecretError("wrong assertion type")
    if client.get("challenge") != _b64u(challenge):
        raise SecretError("challenge mismatch")
    origin = client.get("origin")
    if origin != "https://" + key["rp_id"] and not (
            key["rp_id"] == "localhost" and isinstance(origin, str) and _LOCAL_ORIGIN_RE.match(origin)):
        raise SecretError("origin mismatch")
    if len(auth) < 37:
        raise SecretError("authenticator data too short")
    digest = hashes.Hash(hashes.SHA256())
    digest.update(key["rp_id"].encode())
    if digest.finalize() != auth[:32]:
        raise SecretError("rp id mismatch")
    if not auth[32] & 0x01:
        raise SecretError("user presence flag not set")
    if not auth[32] & 0x04:
        raise SecretError("user verification flag not set")
    count = int.from_bytes(auth[33:37], "big")
    previous = last_counts.get(key["id"], 0)
    if (count or previous) and count <= previous:
        raise SecretError("signature counter did not increase")
    digest = hashes.Hash(hashes.SHA256())
    digest.update(client_raw)
    try:
        public = serialization.load_der_public_key(key["spki"])
        if not isinstance(public, ec.EllipticCurvePublicKey) or public.curve.name != "secp256r1":
            raise ValueError("not P-256")
        public.verify(signature, auth + digest.finalize(), ec.ECDSA(hashes.SHA256()))
    except Exception as exc:  # noqa: BLE001 - any failure is a refusal
        raise SecretError("bad signature") from exc
    last_counts[key["id"]] = count
    return count


class Approvals:
    """Pending taps and open windows for ONE user's broker. In memory on
    purpose: a restart closes every window."""

    def __init__(self, issuer, user, passkeys_path, clock=time.monotonic):
        self.issuer = issuer
        self.user = user
        self.passkeys_path = passkeys_path
        self.clock = clock
        self.lock = threading.Lock()
        self.pending = {}
        self.windows = {}      # target name -> {"until", "key", "uses"}
        self.results = {}      # approval id -> state, kept briefly
        self.counts = {}

    def _reap(self):
        now = self.clock()
        for rid in [r for r, p in self.pending.items() if p["deadline"] <= now]:
            self.pending.pop(rid)
            self.results[rid] = {"state": "expired", "keep": now + 300}
        for rid in [r for r, v in self.results.items() if v["keep"] <= now]:
            self.results.pop(rid)
        for name in [n for n, w in self.windows.items() if w["until"] <= now]:
            self.windows.pop(name)

    def _live(self, key, enrolled):
        """The window under `key` if it has not run out and its passkey is
        still enrolled; otherwise it is dropped (a removed passkey must stop
        counting at once, not at the window's end)."""
        win = self.windows.get(key)
        if win is None:
            return None
        if win["until"] <= self.clock() or win["key"] not in enrolled:
            self.windows.pop(key)
            return None
        return win

    def _enrolled(self):
        return {k["id"] for k in load_web_passkeys(self.passkeys_path)}

    def window(self, target_name, profile):
        """The open window for a target, or None."""
        enrolled = self._enrolled()
        with self.lock:
            self._reap()
            win = self._live((profile, target_name), enrolled)
            return dict(win) if win is not None else None

    def consume(self, target_name, profile):
        """Count one mint against the window; a window of 0 seconds is a
        single-use approval."""
        enrolled = self._enrolled()
        with self.lock:
            window = self._live((profile, target_name), enrolled)
            if window is None:
                return None
            if window["uses"] is not None:
                window["uses"] -= 1
                if window["uses"] <= 0:
                    self.windows.pop((profile, target_name))
            return window["key"]

    def request(self, profile, target):
        keys = load_web_passkeys(self.passkeys_path)
        if not keys:
            raise SecretError("no passkey enrolled; add one on the settings page")
        with self.lock:
            self._reap()
            for rid, p in self.pending.items():
                if p["target"]["name"] == target["name"] and p["profile"] == profile:
                    return rid, int(p["deadline"] - self.clock())
            if len(self.pending) >= OIDC_MAX_PENDING:
                raise SecretError("too many pending approvals")
            rid = uuid.uuid4().hex[:16]
            nonce = _b64u(os.urandom(16))
            challenge = approval_challenge(rid, nonce, self.issuer, self.user, profile, target)
            self.pending[rid] = {"target": target, "profile": profile, "challenge": challenge,
                                 "deadline": self.clock() + OIDC_APPROVAL_WAIT}
            return rid, OIDC_APPROVAL_WAIT

    def list_pending(self):
        keys = load_web_passkeys(self.passkeys_path)
        with self.lock:
            self._reap()
            return [{"id": rid, "target": p["target"]["name"], "profile": p["profile"],
                     "windowSeconds": p["target"]["windowSeconds"],
                     "challenge": _b64u(p["challenge"]),
                     "credentials": [{"id": k["id"], "rp_id": k["rp_id"]} for k in keys],
                     "expiresIn": max(1, int(p["deadline"] - self.clock()))}
                    for rid, p in self.pending.items()]

    def answer(self, rid, credential_id, answer):
        """Verify and, on success, open the window. A bad answer leaves the
        request pending (the user may tap again); only expiry or success ends it."""
        keys = {k["id"]: k for k in load_web_passkeys(self.passkeys_path)}
        key = keys.get(credential_id)
        if key is None:
            raise SecretError("unknown passkey")
        with self.lock:
            self._reap()
            p = self.pending.get(rid)
            if p is None:
                raise SecretError("no such approval")
            verify_assertion(key, p["challenge"], answer, self.counts)
            self.pending.pop(rid)
            target = p["target"]
            seconds = target["windowSeconds"]
            self.windows[(p["profile"], target["name"])] = {
                "until": self.clock() + (seconds if seconds else OIDC_APPROVAL_WAIT),
                "key": key["id"], "uses": None if seconds else 1}
            self.results[rid] = {"state": "approved", "keep": self.clock() + 300}

    def deny(self, rid):
        with self.lock:
            if self.pending.pop(rid, None) is None:
                raise SecretError("no such approval")
            self.results[rid] = {"state": "denied", "keep": self.clock() + 300}

    def state(self, rid):
        with self.lock:
            self._reap()
            if rid in self.pending:
                return "pending"
            return self.results.get(rid, {}).get("state", "unknown")

    def list_windows(self):
        with self.lock:
            self._reap()
            now = self.clock()
            return [{"profile": n[0], "target": n[1], "key": w["key"],
                     "expiresIn": int(w["until"] - now)}
                    for n, w in self.windows.items()]

    def revoke(self, target_name=None, profile=None):
        """Close windows: all, or those of one target and/or one profile."""
        with self.lock:
            for key in [k for k in self.windows
                        if (target_name is None or k[1] == target_name)
                        and (profile is None or k[0] == profile)]:
                self.windows.pop(key)


# ---- Which issuer URL --------------------------------------------------------
# One issuer per box: every cloud trust policy contains it, and the key and the
# public files are shared by every user's broker. Order: the explicit option,
# else the custom domain Settings wrote (the first user that has one), else the
# deployment default. The choice is PINNED when the first token is minted: a
# later change of custom domain must not silently break every trust policy,
# so after the first mint the broker keeps the pinned issuer and says so.
CUSTOM_DOMAIN_MARK = "# agent-box custom domain: "
_DNS_NAME_RE = re.compile(r"^(?=.{1,253}\Z)[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+\Z")


def custom_domain_issuer(paths):
    """https://<name>/oidc for the first snippet that names a valid DNS name."""
    for path in paths:
        try:
            text = read_small_file(path, 4096)
        except SecretError:
            continue   # a FIFO, a symlink, a huge file: not ours, skip it
        if text is None:
            continue
        first = text.split("\n", 1)[0]
        if not first.startswith(CUSTOM_DOMAIN_MARK):
            continue
        name = first[len(CUSTOM_DOMAIN_MARK):].strip().lower()
        if _DNS_NAME_RE.match(name) and not re.fullmatch(r"[0-9.]+", name):
            return "https://%s/oidc" % name
    return None


def read_pin(path):
    try:
        value = read_small_file(path, 4096)
    except SecretError as exc:
        raise SecretError("oidc issuer pin unreadable") from exc
    return (value or "").strip() or None


def write_pin(path, issuer):
    """Create-exclusive; an existing pin is never overwritten."""
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, mode=0o755, exist_ok=True)
    tmp = "%s.tmp.%d" % (path, os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(issuer + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def resolve_issuer(explicit, default, domain_files, pin_path):
    """(issuer, note). The pin wins once it exists."""
    wanted = explicit or custom_domain_issuer(domain_files) or default
    pinned = read_pin(pin_path) if pin_path else None
    if pinned is None:
        return wanted, None
    if wanted and wanted != pinned:
        return pinned, ("issuer stays %s (pinned at the first token); %s was not adopted. "
                        "Clouds trust the pinned issuer; remove %s to change it on purpose."
                        % (pinned, wanted, pin_path))
    return pinned, None
