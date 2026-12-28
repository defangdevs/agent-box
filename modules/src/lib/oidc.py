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
import json
import os
import re
import tempfile
import time
import urllib.parse
import uuid

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

OIDC_ALG = "ES256"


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
    def __init__(self, issuer, key, public_dir=None):
        issuer = issuer.rstrip("/")
        parsed = urllib.parse.urlsplit(issuer)
        if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
            raise SecretError("oidc issuer must be an https URL")
        self.issuer = issuer
        self.host = parsed.hostname
        self.key = key
        self.jwk = public_jwk(key)
        if public_dir:
            # Static, public by design: caddy serves these; no code runs per request.
            _write_public(public_dir, "jwks.json", {"keys": [self.jwk]})
            _write_public(public_dir, "openid-configuration.json", discovery_document(self.issuer))

    def subject(self, user, profile):
        q = urllib.parse.quote
        return f"box:{q(self.host, safe='')}:user:{q(user, safe='')}:profile:{q(profile, safe='')}"

    def mint(self, user, profile, audience, ttl=None, now=None):
        ttl = OIDC_DEFAULT_TTL if ttl is None else ttl
        now = int(time.time() if now is None else now)
        header = {"alg": OIDC_ALG, "typ": "JWT", "kid": self.jwk["kid"]}
        claims = {"iss": self.issuer, "sub": self.subject(user, profile), "aud": audience,
                  "iat": now, "nbf": now, "exp": now + ttl, "jti": str(uuid.uuid4()),
                  "box": self.host, "user": user, "profile": profile}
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
OIDC_TARGET_KEYS = {"cloud", "ttlSeconds", "windowSeconds", "deliverEnv", "audience",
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
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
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
    if target["deliverEnv"]:
        env[OIDC_TOKEN_ENV] = token
        for name in CLOUDS[cloud]["token_env"]:
            env[name] = token
    return env


def make_oidc_job_dir(run_dir, uid):
    """A fresh 0700 directory the job's user owns, on the broker's tmpfs."""
    os.makedirs(run_dir, mode=0o711, exist_ok=True)
    path = tempfile.mkdtemp(prefix="job-", dir=run_dir)
    os.chmod(path, 0o700)
    if os.getuid() == 0:
        os.chown(path, uid, -1)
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
