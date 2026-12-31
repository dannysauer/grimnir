"""The size limit on a serialized model, shared by every service that holds one."""

from __future__ import annotations

# Nornir won't upload a larger model, Freki won't store one, and Völva won't
# download one. The memory limits in bifrost/compose.yaml and the Helm chart
# are sized to it: storing a model costs Freki about three times this, and
# loading one costs Völva about seven times it.
MAX_MODEL_BYTES = 128 * 2**20
