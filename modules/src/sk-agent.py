#!/usr/bin/env python3
"""agent-box-sk-agent: an ssh-agent whose signatures come from a browser.

Issue #1117. The agent holds no private key. It lists enrolled WebAuthn
P-256 credentials as sk-ecdsa-sha2-nistp256@openssh.com identities and, for a
SSH userauth sign request, hands the payload to a browser as a WebAuthn
challenge. The browser's assertion is turned into OpenSSH's
webauthn-sk-ecdsa-sha2-nistp256@openssh.com signature (PROTOCOL.u2f), which
stock sshd verifies.

This file is the protocol core: wire parsing, the userauth gate, signature
conversion, and a small socket server with a pluggable "asker". The browser
transport lives in the settings daemon.
"""

import base64
import hashlib
import json
import os
import socket
import struct
import sys
import threading

SK_TYPE = b"sk-ecdsa-sha2-nistp256@openssh.com"
WEBAUTHN_SIG = b"webauthn-sk-ecdsa-sha2-nistp256@openssh.com"

AGENT_FAILURE = 5
AGENT_SUCCESS = 6
REQUEST_IDENTITIES = 11
IDENTITIES_ANSWER = 12
SIGN_REQUEST = 13
SIGN_RESPONSE = 14
EXTENSION = 27
USERAUTH_REQUEST = 50
MAX_MESSAGE = 262144
MAX_STRING = 65536

SESSION_BIND = b"session-bind@openssh.com"


class ProtocolError(Exception):
    pass


def pack_string(data):
    return struct.pack(">I", len(data)) + data


def pack_mpint(value):
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if raw and raw[0] & 0x80:
        raw = b"\0" + raw
    return pack_string(raw)


class Reader:
    def __init__(self, data):
        self.data = data
        self.pos = 0

    def take(self, count):
        if count < 0 or self.pos + count > len(self.data):
            raise ProtocolError("truncated message")
        out = self.data[self.pos:self.pos + count]
        self.pos += count
        return out

    def byte(self):
        return self.take(1)[0]

    def u32(self):
        return struct.unpack(">I", self.take(4))[0]

    def string(self):
        size = self.u32()
        if size > MAX_STRING:
            raise ProtocolError("string too long")
        return self.take(size)

    def done(self):
        return self.pos == len(self.data)


def public_blob(point, application):
    """The authorized_keys blob of an sk-ecdsa key (point is 65 bytes)."""
    if len(point) != 65 or point[0] != 4:
        raise ValueError("expected an uncompressed P-256 point")
    return (pack_string(SK_TYPE) + pack_string(b"nistp256")
            + pack_string(point) + pack_string(application))


def authorized_keys_line(point, application, label):
    blob = public_blob(point, application)
    return "%s %s %s" % (SK_TYPE.decode(), base64.b64encode(blob).decode(),
                         label)


def spki_point(spki):
    """The uncompressed point from a P-256 SubjectPublicKeyInfo DER."""
    point = spki[-65:]
    if len(spki) < 65 or point[0] != 4:
        raise ValueError("not a P-256 SubjectPublicKeyInfo")
    return point


def der_ecdsa_to_rs(der):
    """(r, s) integers from a DER ECDSA-Sig-Value."""
    def length(buf, pos):
        if pos >= len(buf):
            raise ValueError("truncated DER")
        first = buf[pos]
        if first < 0x80:
            return first, pos + 1
        count = first & 0x7F
        if count == 0 or count > 2:
            raise ValueError("bad DER length")
        return int.from_bytes(buf[pos + 1:pos + 1 + count], "big"), \
            pos + 1 + count

    if not der or der[0] != 0x30:
        raise ValueError("not a DER sequence")
    total, pos = length(der, 1)
    if pos + total != len(der):
        raise ValueError("bad DER sequence length")
    values = []
    for _ in range(2):
        if pos >= len(der) or der[pos] != 0x02:
            raise ValueError("expected a DER integer")
        size, pos = length(der, pos + 1)
        if pos + size > len(der):
            raise ValueError("truncated DER integer")
        values.append(int.from_bytes(der[pos:pos + size], "big"))
        pos += size
    if pos != len(der):
        raise ValueError("trailing DER bytes")
    return tuple(values)


def parse_userauth(payload):
    """Parse the data ssh asks an agent to sign, or raise ProtocolError.

    Only an SSH userauth request for the publickey method passes. That keeps
    the agent from signing arbitrary data (for example ssh-keygen -Y sign).
    """
    rd = Reader(payload)
    session_id = rd.string()
    if rd.byte() != USERAUTH_REQUEST:
        raise ProtocolError("not a userauth request")
    user = rd.string()
    service = rd.string()
    method = rd.string()
    if method != b"publickey" and method != b"publickey-hostbound-v00@openssh.com":
        raise ProtocolError("not publickey authentication")
    if rd.byte() != 1:
        raise ProtocolError("not a signed publickey request")
    rd.string()  # algorithm name
    key_blob = rd.string()
    host_key = b""
    if method != b"publickey":
        host_key = rd.string()
    if not rd.done():
        raise ProtocolError("trailing userauth bytes")
    if service != b"ssh-connection":
        raise ProtocolError("unexpected service")
    # SHA-256, SHA-384 or SHA-512 exchange hash
    if len(session_id) not in (32, 48, 64):
        raise ProtocolError("unexpected session id length")
    return {"session_id": session_id, "user": user.decode("utf-8", "replace"),
            "key_blob": key_blob, "host_key": host_key}


def build_signature(assertion):
    """The webauthn sk-ecdsa signature blob from a browser assertion.

    assertion: authenticator_data, client_data_json, signature (DER), all
    bytes. The origin is taken from clientDataJSON exactly as written.
    """
    auth = assertion["authenticator_data"]
    client = assertion["client_data_json"]
    if len(auth) < 37:
        raise ValueError("authenticator data too short")
    r, s = der_ecdsa_to_rs(assertion["signature"])
    flags = auth[32]
    counter = auth[33:37]
    try:
        origin = json.loads(client)["origin"].encode()
    except (ValueError, KeyError, AttributeError):
        raise ValueError("clientDataJSON has no origin")
    extensions = b""
    if flags & 0x80:
        extensions = auth[37:]
    inner = pack_mpint(r) + pack_mpint(s)
    body = (pack_string(WEBAUTHN_SIG) + pack_string(inner)
            + bytes([flags]) + counter + pack_string(origin)
            + pack_string(client) + pack_string(extensions))
    return body


def sign_response(signature_body):
    # sk signatures are flat: type string, then the fields, all inside the
    # single string of the agent's SIGN_RESPONSE.
    return bytes([SIGN_RESPONSE]) + pack_string(signature_body)


def challenge_b64url(payload):
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode()


class Agent:
    """Protocol handler. asker(request) -> assertion dict or None."""

    def __init__(self, keys, asker):
        # keys: list of {"point": bytes, "application": bytes, "label": str,
        #                "credential_id": bytes}
        self.keys = keys
        self.asker = asker

    def identities(self):
        out = bytes([IDENTITIES_ANSWER]) + struct.pack(">I", len(self.keys))
        for key in self.keys:
            out += pack_string(public_blob(key["point"], key["application"]))
            out += pack_string(key["label"].encode())
        return out

    def find(self, blob):
        for key in self.keys:
            if public_blob(key["point"], key["application"]) == blob:
                return key
        return None

    def handle(self, message, state):
        rd = Reader(message)
        kind = rd.byte()
        if kind == REQUEST_IDENTITIES:
            return self.identities()
        if kind == EXTENSION:
            name = rd.string()
            if name == SESSION_BIND:
                # Record the server host key for the prompt. The signature
                # proof is not checked: the agent only displays the key.
                state["host_key"] = rd.string()
                return bytes([AGENT_SUCCESS])
            return bytes([AGENT_FAILURE])
        if kind != SIGN_REQUEST:
            return bytes([AGENT_FAILURE])
        blob = rd.string()
        payload = rd.string()
        rd.u32()  # flags
        key = self.find(blob)
        if key is None:
            return bytes([AGENT_FAILURE])
        try:
            info = parse_userauth(payload)
        except ProtocolError:
            return bytes([AGENT_FAILURE])
        if info["key_blob"] != blob:
            return bytes([AGENT_FAILURE])
        host_key = info["host_key"] or state.get("host_key", b"")
        fingerprint = ""
        if host_key:
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(host_key).digest()).decode().rstrip("=")
        assertion = self.asker({
            "challenge": challenge_b64url(payload),
            "credential_id": base64.urlsafe_b64encode(
                key["credential_id"]).rstrip(b"=").decode(),
            "rp_id": key["application"].decode(),
            "user": info["user"],
            "host_fingerprint": fingerprint,
        })
        if not assertion:
            return bytes([AGENT_FAILURE])
        try:
            return sign_response(build_signature(assertion))
        except ValueError:
            return bytes([AGENT_FAILURE])


def serve_connection(agent, conn):
    state = {}
    try:
        while True:
            head = b""
            while len(head) < 4:
                chunk = conn.recv(4 - len(head))
                if not chunk:
                    return
                head += chunk
            size = struct.unpack(">I", head)[0]
            if size == 0 or size > MAX_MESSAGE:
                return
            body = b""
            while len(body) < size:
                chunk = conn.recv(size - len(body))
                if not chunk:
                    return
                body += chunk
            try:
                reply = agent.handle(body, state)
            except ProtocolError:
                reply = bytes([AGENT_FAILURE])
            conn.sendall(pack_string(reply))
    finally:
        conn.close()


def serve(path, agent):
    if os.path.exists(path):
        os.unlink(path)
    old = os.umask(0o177)
    try:
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(path)
    finally:
        os.umask(old)
    listener.listen(8)
    while True:
        conn, _ = listener.accept()
        threading.Thread(target=serve_connection, args=(agent, conn),
                         daemon=True).start()


if __name__ == "__main__":
    sys.stderr.write("agent-box-sk-agent: the browser transport is not wired "
                     "yet (issue #1117)\n")
    sys.exit(2)
