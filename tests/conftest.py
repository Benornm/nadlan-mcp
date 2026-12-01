import os

os.environ.setdefault("MCP_SECRET", "test-secret-for-local-tests-only")
os.environ.setdefault("MCP_OWNER_SECRET", "dummy-owner-secret")
os.environ.setdefault("PUBLIC_BASE_URL", "http://testserver")
os.environ.setdefault("MCP_ALLOW_REGISTRATION", "true")
