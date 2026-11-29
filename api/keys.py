"""Stable signing keys.

Every key is derived from one secret seed (XRYPTO_KEY_SEED, kept in Secret
Manager), so the assurance key and the hosted agents' keys survive restarts
and redeploys, and attestations issued last month still verify today.

Agents run by other companies would hold their own keys; these derived keys
are only for the agents Xrypto hosts itself.
"""
import hashlib
import os
import secrets
import sys

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_seed = os.environ.get("XRYPTO_KEY_SEED")
if not _seed:
    _seed = secrets.token_hex(32)
    print("WARNING: XRYPTO_KEY_SEED not set; using a throwaway seed. Attestations will not "
          "verify after a restart.", file=sys.stderr)


def derive_key(label: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(hashlib.sha256(f"{_seed}:{label}".encode()).digest())
