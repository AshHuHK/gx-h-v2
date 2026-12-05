"""A positive public completion from the scripted peer, separate from generating a GX result."""
from gx_core.domain import ids
from gx_core.hostobs.app_server_client import ReceivedMessage
from acceptance.v622.test_close import CloseStudy, SurveyedStudy


def complete(roots, params, body):
    if params["tool"] in ("gx_read_source", "gx_read_artifact"):
        item = dict(id=params["callId"], tool=params["tool"], type="dynamicToolCall", arguments=params["arguments"],
                    status="completed", success=True, contentItems=[dict(type="inputText", text=ids.canonical_json(body))])
        roots._observe(ReceivedMessage(1, dict(method="item/completed", params=dict(
            threadId=params["threadId"], turnId=params["turnId"], item=item))))
    return body


def call(roots, params):
    return complete(roots, params, roots._call(params))


class ConfirmedReads:
    def call(self, actor, tool, args, key):
        body = super().call(actor, tool, args, key)
        return complete(self.roots, dict(threadId=actor.thread, turnId=actor.turn,
                        tool=tool, arguments=args, callId=key), body)


class ConfirmedCloseStudy(ConfirmedReads, CloseStudy):
    pass


class ConfirmedSurveyedStudy(ConfirmedReads, SurveyedStudy):
    pass
