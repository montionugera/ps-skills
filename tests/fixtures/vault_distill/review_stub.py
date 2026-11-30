#!/usr/bin/env python3
"""Stand-in for the Opus review call: one draft request on stdin, verdict $REVIEW_STUB_VERDICT (default publish).

Logs the request plus the draft text to $REVIEW_STUB_LOG. REVIEW_STUB_FAIL=1 exits 1; REVIEW_STUB_INVALID=1 prints
something that is not a verdict. $REVIEW_STUB_REASON replaces the reason "stub".
"""
import json
import os
import sys

req = json.loads(sys.stdin.read())
log = os.environ.get("REVIEW_STUB_LOG")
if log:
    with open(log, "a") as handle:
        handle.write(json.dumps({**req, "text": open(req["draft"]).read()}) + "\n")
if os.environ.get("REVIEW_STUB_FAIL") == "1":
    sys.exit(1)
if os.environ.get("REVIEW_STUB_INVALID") == "1":
    print(json.dumps({"verdict": "maybe"}))
    sys.exit(0)
print(json.dumps({"verdict": os.environ.get("REVIEW_STUB_VERDICT", "publish"),
                  "reason": os.environ.get("REVIEW_STUB_REASON", "stub"), "duplicate_of": "",
                  "body": os.environ.get("REVIEW_STUB_BODY", "")}))
