"""The boot-time check every patch of private Synapse code runs.

A feature that replaces a Synapse internal mirrors or wraps code that was read
for one exact Synapse version. The rule (delayed-push.instructions.md,
"Synapse private API requirement") is that such a feature refuses to start on
any other version, so an upgrade fails loudly at boot rather than quietly at
the first call into internals that have moved.
"""

from __future__ import annotations

import synapse


def require_audited_synapse_version(
    feature: str, *, required_version: str, audited_version: str
) -> None:
    """Raise unless both the config and the running Synapse name the version
    this commit's patch was audited for.

    ``audited_version`` is a property of the code, not of configuration: the
    config's ``require_synapse_version`` can only confirm it, never select a
    different one, so a stale inventory claim cannot boot a patch against
    internals it was not audited for.
    """
    if required_version != audited_version:
        raise ValueError(
            f"{feature} is enabled with "
            f"require_synapse_version={required_version!r}, but this "
            "synapse-pangea-chat commit's patch body was audited for Synapse "
            f"{audited_version}. Update the config to confirm the "
            f"audited version, or disable {feature}"
        )
    # synapse.__version__ can carry a git suffix ("1.159.0 (b=main,abc1234)")
    # when the install sits inside a git checkout; compare the base version.
    actual_version = getattr(synapse, "__version__", "") or ""
    if actual_version.split(" ")[0] != audited_version:
        raise ValueError(
            f"{feature} is enabled but this synapse-pangea-chat commit was "
            f"audited for Synapse {audited_version}; running Synapse "
            f"{actual_version or 'unknown'}"
        )
