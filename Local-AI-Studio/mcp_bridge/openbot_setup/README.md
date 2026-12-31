# OpenBot and T3 Code

Register a local stdio MCP server with the absolute path to Local-AI-Detector/.venv/Scripts/python.exe as the command. Pass the absolute path to mcp_bridge/openbot_setup/openbot_mcp_stdio.py as the sole argument. The wrapper reads the adjacent bridge configuration on every request and calls loopback only. No token belongs in client configuration.

The Windows bridge must be running. See SKILL.md for the agent workflow. Use the authenticated REST artifact endpoint for binary documents. Never paste base64 into a prompt.
