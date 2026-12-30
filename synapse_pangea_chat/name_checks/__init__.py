"""Server-side checks on display names (client#10023); see hook.py."""

from synapse_pangea_chat.name_checks.hook import configure_name_checks

__all__ = ["configure_name_checks"]
