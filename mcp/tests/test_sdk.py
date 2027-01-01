"""Run inside mcp/ with python -m unittest discover -s tests."""
import base64
import json
import unittest
from importlib.metadata import PackageNotFoundError, version
from unittest.mock import AsyncMock, patch

try:
    version("mcp")
except PackageNotFoundError:
    raise unittest.SkipTest("Optional Binggo MCP SDK is not installed")

from binggo_mcp import server


class LoginTools(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_encodes_both_login_replies_as_image_and_job(self):
        job = {"id": 7, "action": "login", "state": "running", "result": {"qrcode_refreshed_at": 5}}
        api = AsyncMock()
        api.get_json.side_effect = [{"state": "idle"}, job, job]
        api.post_json.return_value = {"job": job}
        api.get_bytes.return_value = b"offline image"
        with patch.object(server, "_client", api):
            for name, args in (("account_login", {}), ("account_login_qrcode", {"job_id": 7})):
                result = await server.mcp.call_tool(name, args)
                image, meta = getattr(result, "content", result)
                self.assertEqual(image.type, "image")
                self.assertEqual(base64.b64decode(image.data), b"offline image")
                self.assertEqual(json.loads(meta.text)["job"]["id"], 7)
