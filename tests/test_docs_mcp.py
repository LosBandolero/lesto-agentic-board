"""README.md and docs/mcp.md (TKT-273): what `claude mcp list` really prints after registering the server.

In a folder Claude Code has not been used in, `claude mcp list` (2.1.353) does not check the server and prints
"Not checked (folder not trusted; run `claude` here)". The docs promised "Connected" without that condition, so a
correct first setup looked broken.
"""
import unittest

from harness import ROOT

NOT_CHECKED = "Not checked (folder not trusted; run `claude` here)"


class ClaudeMcpListWording(unittest.TestCase):
    def test_connected_is_never_promised_without_the_untrusted_folder_case(self):
        for rel in ("README.md", "docs/mcp.md"):
            with self.subTest(doc=rel):
                text = (ROOT / rel).read_text()
                self.assertIn("claude mcp list", text)
                self.assertIn("Connected", text)
                self.assertIn(NOT_CHECKED, text)
                self.assertIn("accept the trust prompt", text)
                self.assertLess(abs(text.index(NOT_CHECKED) - text.index("Connected")), 400,
                                "the two outcomes are described together")


if __name__ == "__main__":
    unittest.main()
