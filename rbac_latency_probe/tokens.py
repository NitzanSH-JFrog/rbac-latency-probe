"""Token resolution + scoped-token minting for the inference token-variant matrix.

The probe can exercise the same model under several bearer-token variants in one
run, so we can measure whether token scope / lifetime changes RBAC latency:

  - direct        : the existing model-invoke token from env (tenant.token_env)
  - admin         : a raw admin token from env (access.admin_token_env), used as-is
  - scoped-short  : a token minted from the admin token, scoped to the FS-query role,
                    with a short expiry (access.short_expires_s)
  - scoped-long   : same scope, long expiry (access.long_expires_s)

Minting mirrors the proven pattern in mlops-runtime/utils/token_utils.py: POST to
the JFrog Access API with a `scope` and `expires_in`, authorised by the admin token.

Resolution is fail-fast: a missing env var or a non-2xx mint aborts the whole run
(SystemExit) *before* any benchmarking starts, so we never half-run a matrix.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os

import requests

from .config import Config

# The canonical variant names. `matrix` is an alias that expands to the three
# non-default variants (admin token kept as-is per design, so its lifetime axis
# collapses to a single cell).
DIRECT = "direct"
ADMIN = "admin"
SCOPED_SHORT = "scoped-short"
SCOPED_LONG = "scoped-long"
MODEL_READ = "model-read"  # negative control: should be REJECTED on /predict

ALL_VARIANTS = (DIRECT, ADMIN, SCOPED_SHORT, SCOPED_LONG, MODEL_READ)
MATRIX_VARIANTS = (ADMIN, SCOPED_SHORT, SCOPED_LONG)

# Variants minted from the scoped/read role (vs read-as-env admin/direct).
_MINTED_SCOPED = frozenset({SCOPED_SHORT, SCOPED_LONG, MODEL_READ})

# Variants that do not need the admin token / access config.
_NON_SCOPED = frozenset({DIRECT, ADMIN})


def access_base_url(cfg: Config) -> str:
    """The JFrog platform host that serves the Access API.

    Prefer an explicit `access.base_url`; otherwise derive it from the ML
    inference host in `tenant.base_url` by dropping the `ml.` subdomain label
    (`https://x.ml.jfrog.io` -> `https://x.jfrog.io`). The Access API does not
    live on the `.ml.` inference subdomain.
    """
    access = cfg.access
    if access is not None and access.base_url:
        return access.base_url
    return cfg.tenant.base_url.replace(".ml.jfrog.io", ".jfrog.io")


def build_scope(project_id: str, role: str) -> str:
    """Build the JFrog applied-permissions scope string for a project role.

    Matches mlops-runtime exactly: applied-permissions/roles:{project}:"{role}".
    """
    return f'applied-permissions/roles:{project_id}:"{role}"'


def mint_scoped_token(
    base_url: str, admin_token: str, scope: str, expires_in: int, timeout_s: float
) -> str:
    """Exchange an admin token for a scoped, time-limited access token.

    POSTs to {base_url}/access/api/v1/tokens. Returns the minted access_token.
    Raises requests.HTTPError on a non-2xx response (caller turns this into a
    SystemExit for a clean abort).
    """
    url = f"{base_url.rstrip('/')}/access/api/v1/tokens"
    payload = {"expires_in": expires_in, "scope": scope}
    headers = {"Authorization": f"Bearer {admin_token}"}
    resp = requests.post(url, json=payload, headers=headers, timeout=timeout_s)
    resp.raise_for_status()
    return resp.json()["access_token"]


def parse_tokens_arg(raw: str) -> list[str]:
    """Parse the --tokens CLI value into an ordered, de-duplicated variant list.

    Accepts a comma-separated list of variant names, or the alias `matrix`
    (expands to admin,scoped-short,scoped-long). Unknown names abort.
    """
    out: list[str] = []
    for token in raw.split(","):
        token = token.strip()
        if not token:
            continue
        names = list(MATRIX_VARIANTS) if token == "matrix" else [token]
        for name in names:
            if name not in ALL_VARIANTS:
                raise SystemExit(
                    f"--tokens: unknown variant {name!r}. "
                    f"Choose from {', '.join(ALL_VARIANTS)} (or the alias 'matrix')."
                )
            if name not in out:
                out.append(name)
    if not out:
        raise SystemExit("--tokens resolved to an empty list")
    return out


def _require_env(var: str, variant: str) -> str:
    val = os.environ.get(var)
    if not val:
        raise SystemExit(
            f"{var} env var is required for --tokens variant {variant!r}"
        )
    return val


def _needs_access_block(variant: str) -> bool:
    """Every variant except `direct` reads the admin token (whose env-var name
    lives in the access block), so all of them need an `access:` block."""
    return variant != DIRECT


def precheck_token_requirements(selected: list[str], cfg: Config) -> None:
    """Fail-fast validation of token prerequisites — env vars + config — with
    NO network calls. Run once up front so we never start benchmarking a matrix
    that is doomed to fail on a later variant's missing env var.

    Minting itself is deferred to `resolve_token` (just-in-time, per variant) so
    a short-lived token's expiry clock starts when its benchmark group runs, not
    at the start of the whole matrix.
    """
    if any(_needs_access_block(v) for v in selected) and cfg.access is None:
        raise SystemExit(
            "admin/scoped token variants require an `access:` block in config.yaml "
            "(project_id, scoped_role, admin_token_env)."
        )
    for variant in selected:
        if variant == DIRECT:
            _require_env(cfg.tenant.token_env, variant)
        else:
            assert cfg.access is not None  # guaranteed by the check above
            _require_env(cfg.access.admin_token_env, variant)
            if variant == MODEL_READ and not cfg.access.read_role:
                raise SystemExit(
                    "the 'model-read' token variant requires `access.read_role` "
                    "in config.yaml (the read-only role to scope the token to)."
                )


def resolve_token(variant: str, cfg: Config, *, timeout_s: float) -> str:
    """Resolve a single variant to a concrete bearer token, minting if needed.

    Call this just before the variant's benchmark group runs so that a minted
    short-lived token is freshest at point of use. Reads env for `direct`/`admin`;
    mints via the Access API for `scoped-*`. A failed mint raises SystemExit.
    """
    if variant == DIRECT:
        return _require_env(cfg.tenant.token_env, variant)

    access = cfg.access
    if access is None:
        raise SystemExit(
            "admin/scoped token variants require an `access:` block in config.yaml "
            "(project_id, scoped_role, admin_token_env)."
        )
    admin_token = _require_env(access.admin_token_env, variant)

    if variant == ADMIN:
        return admin_token

    role, expires_in = _minted_role_and_expiry(variant, access)
    scope = build_scope(access.project_id, role)
    try:
        return mint_scoped_token(
            access_base_url(cfg), admin_token, scope, expires_in, timeout_s
        )
    except requests.RequestException as exc:
        raise SystemExit(
            f"failed to mint {variant!r} token (scope={scope}, "
            f"expires_in={expires_in}): {exc}"
        )


def _minted_role_and_expiry(variant: str, access) -> tuple[str, int]:
    """The (role, expires_in) a minted-scoped variant requests. `model-read`
    uses the read-only role at the long expiry (its lifetime is irrelevant — it
    should be rejected regardless)."""
    if variant == MODEL_READ:
        if not access.read_role:
            raise SystemExit(
                "the 'model-read' token variant requires `access.read_role` in config.yaml."
            )
        return access.read_role, access.long_expires_s
    expires_in = access.short_expires_s if variant == SCOPED_SHORT else access.long_expires_s
    return access.scoped_role, expires_in


def token_fingerprint(token: str) -> str:
    """A short, non-reversible fingerprint of a token so two tokens can be told
    apart in logs without exposing the secret."""
    return hashlib.sha256(token.encode()).hexdigest()[:12]


def decode_jwt_claims(token: str) -> dict | None:
    """Decode (without verifying) the claims of a JFrog Access JWT.

    JFrog access tokens are JWTs: header.payload.signature. We base64url-decode
    the payload only — this exposes non-secret claims (subject, scope, expiry).
    The signature is never needed and forging requires the server's key, so this
    is safe to print. Returns None for non-JWT (reference) tokens.
    """
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1]
    payload += "=" * (-len(payload) % 4)  # restore base64 padding
    try:
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return None


def scope_claim(claims: dict | None) -> str:
    """Best-effort extraction of the permission/scope claim from JWT claims.
    JFrog uses `scp` (space-delimited) for the granted scope."""
    if not claims:
        return "(opaque / non-JWT token — scope not introspectable)"
    for key in ("scp", "scope", "permissions"):
        if key in claims:
            val = claims[key]
            return val if isinstance(val, str) else json.dumps(val)
    return "(no scope claim found)"


def validation_variant(selected: list[str]) -> str:
    """Pick which variant's token to use for the pre-run FS user_id probe.

    Prefer a non-scoped token (direct/admin) so a scoped-token *permission*
    failure doesn't masquerade as "user_id not online". Falls back to the first
    selected variant if only scoped tokens were requested.
    """
    for variant in selected:
        if variant in _NON_SCOPED:
            return variant
    return selected[0]
