"""The header every Grimnir client sends on state-changing requests to Freki."""

from __future__ import annotations

# Freki rejects POST, PUT, PATCH, and DELETE requests under /api/ that lack
# this header. The value names the client, such as "nornir" or "volva".
CLIENT_HEADER = "X-Grimnir-Client"
