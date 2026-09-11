from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from gvisor_chatgpt_app.request_guard import DistributedRequestGuard, GuardLimits, operation_is_write


class RequestGuardTest(unittest.TestCase):
    def test_atomic_counter_uses_hashed_identity_and_ttl(self) -> None:
        table = MagicMock()
        guard = DistributedRequestGuard(table, GuardLimits(read_per_minute=4, write_per_minute=2))

        with patch("time.time", return_value=600):
            guard.enforce("authenticated-identity", "create_sandbox", write=True)

        call = table.update_item.call_args.kwargs
        self.assertTrue(call["Key"]["tenant_id"].startswith("GUARD#"))
        self.assertNotIn("authenticated-identity", str(call["Key"]))
        self.assertEqual(call["Key"]["resource_key"], "RATE#write#10")
        self.assertEqual(call["ExpressionAttributeValues"][":maximum"], 2)
        self.assertEqual(call["ExpressionAttributeValues"][":expires"], 780)

    def test_operation_classification(self) -> None:
        self.assertFalse(operation_is_write("get_sandbox"))
        self.assertFalse(operation_is_write("list_sandboxes"))
        self.assertFalse(operation_is_write("read_workspace_file"))
        self.assertTrue(operation_is_write("create_sandbox"))
        self.assertTrue(operation_is_write("run_command"))


if __name__ == "__main__":
    unittest.main()
