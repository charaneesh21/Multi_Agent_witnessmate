"""The Research agent as its own small app. Start it with: python -m research_service"""

import os

# The A2A library has its own old tracing. Ours has a list of allowed fields, so use
# only ours. Must be set before the library is imported.
os.environ["OTEL_INSTRUMENTATION_A2A_SDK_ENABLED"] = "false"
