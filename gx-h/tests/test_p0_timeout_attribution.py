"""Local transport diagnostics do not persist RPC arguments, callback values or peer messages."""
from contextlib import ExitStack
import json
import unittest
from unittest.mock import patch

from gx_core.hostobs import app_server_client as app
from gx_core.p0 import driver
from tests.test_app_server_client import MemoryTransport
from tests.test_p0_wait_leases import WaitLeases


class TimeoutAttribution(unittest.TestCase):
    def test_retained_wait_distinguishes_read_idle_processing_and_write(self):
        for stage,method in (("read","thread/read"),("read",None),("processing","item/tool/call"),
                             ("write","item/tool/call"),("write","turn/start")):
            with self.subTest(stage=stage,method=method), ExitStack() as stack:
                fixture = WaitLeases()
                stack.callback(fixture.doCleanups)
                fixture.setUp()
                secret = "PRIVATE-SENTINEL"
                tool = {"id":99,"method":"item/tool/call","params":{"arguments":{"private":secret}}}
                pipe = MemoryTransport([tool] if method=="item/tool/call" else [])
                def callback(_):
                    if stage == "processing":
                        raise app.AppServerToolTimeout(secret)
                    return {"value":secret}
                client = stack.enter_context(app.AppServerClient(transport=pipe,on_server_request=callback))
                if stage in ("read","write"):
                    stream = pipe.read_line if stage=="read" else pipe.write_line
                    original = stream
                    def block(*args):
                        if stage=="write" and method=="item/tool/call" and b'"result"' not in args[0]:
                            return original(*args)
                        raise app.AppServerTimeout(secret)
                    stack.enter_context(patch.object(pipe,stream.__name__,side_effect=block))
                run = driver.Driver(fixture.db,fixture.directory,fixture.run)
                run._native,run.offline = fixture.roots,False
                stack.callback(run.close)
                def attempt(_):
                    if method in ("thread/read","turn/start","item/tool/call"):
                        return client.request("thread/read" if method=="item/tool/call" else method, {"value":secret})
                    return client.run_until(lambda _: True)
                run._native_call("connection",fixture.run,attempt)
                row, = driver.native_waits(fixture.db,fixture.run)
                self.assertEqual((row.get("rpc_method"), row.get("timeout_stage")),(method,stage))
                self.assertNotIn(secret,json.dumps(row))
