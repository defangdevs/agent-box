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
