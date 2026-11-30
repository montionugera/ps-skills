#!/usr/bin/env python3
"""Stand-in for vault-engine in vault-distill tests.

`context ...` prints the file named by $ENGINE_STUB_CONTEXT (or nothing). `validate <path>` passes when the
file declares schema knowledge/v1. `publish-knowledge <path> <category> <author>` copies the draft to
04_Knowledge/concepts/ and refuses, like the engine (exit 8), when that file or a note with the same id exists.
ENGINE_STUB_IDSCAN=1 exits 1 as on an unparseable note; ENGINE_STUB_FAIL=1 exits 1 with "already exists" in the text; ENGINE_STUB_NO_WRITE=1 exits 0 and writes nothing;
ENGINE_STUB_EXIT=<n> writes the note and then exits n. Each call is logged to $ENGINE_STUB_LOG, a publish with the
ledger states of that moment as the last element.
"""
import json
import hashlib
import os
import re
import sys
from pathlib import Path

log = os.environ.get("ENGINE_STUB_LOG")
if log:
    entry = sys.argv[1:]
    if sys.argv[1] == "publish-knowledge":
        ledger = Path(os.environ["HOME"]) / ".claude" / "state" / "vault-distill" / "drafts.json"
        entry = entry + [{k: e["state"] for k, e in json.loads(ledger.read_text()).items()} if ledger.exists() else {}]
    with open(log, "a") as handle:
        handle.write(json.dumps(entry) + "\n")
if sys.argv[1] == "context":
    path = os.environ.get("ENGINE_STUB_CONTEXT")
    if path and os.path.exists(path):
        sys.stdout.write(open(path).read())
elif sys.argv[1] == "validate":
    text = open(sys.argv[2]).read()
    if os.environ.get('ENGINE_STUB_VALIDATE_FIXED_FAIL') == '1' and 'Corrected' in text:
        sys.exit(1)
    sys.exit(0 if 'schema: "knowledge/v1"' in text or "schema: knowledge/v1" in text else 1)
elif sys.argv[1] in ("read-record", "commit"):
    root = Path(os.environ["VAULT_ROOT"])
    paths = list((root / "04_Knowledge").rglob("*.md"))
    path = next((p for p in paths if re.search(r'^id:\s*["\']?' + re.escape(sys.argv[2]) + r'["\']?\s*$', p.read_text(), re.M)), None)
    if path is None:
        sys.exit("missing record")
    text = path.read_text()
    sha = hashlib.sha256(text.encode()).hexdigest()
    if sys.argv[1] == "read-record":
        tags = re.search(r'^tags:\s*(.*)$', text, re.M)
        status = re.search(r'^status:\s*["\']?([^"\'\n]+)', text, re.M)
        print(json.dumps({'record_id': sys.argv[2], 'sha256': sha, 'path': str(path.relative_to(root)),
                          'frontmatter': {'tags': json.loads(tags.group(1)) if tags else [],
                                          'status': status.group(1) if status else ''}}))
    else:
        if sys.argv[3] != sha:
            sys.exit('conflict')
        updates = json.loads(sys.argv[5])
        for key, value in updates.items():
            line = key + ': ' + json.dumps(value)
            text, count = re.subn(r'^' + re.escape(key) + r':.*$', lambda _: line, text, count=1, flags=re.M)
            if not count:
                text = text.replace('\n---\n', '\n' + line + '\n---\n', 1)
        path.write_text(text)
elif sys.argv[1] == "rebuild-index":
    if os.environ.get('ENGINE_STUB_REBUILD_FAIL') == '1':
        sys.exit('rebuild failed')
elif sys.argv[1] == "archive-knowledge":
    if os.environ.get('ENGINE_STUB_ARCHIVE_FAIL') == '1':
        sys.exit('archive failed')
    root = Path(os.environ["VAULT_ROOT"])
    paths = list((root / "04_Knowledge").rglob("*.md"))
    path = next((p for p in paths if re.search(r'^id:\s*["\']?' + re.escape(sys.argv[2]) + r'["\']?\s*$', p.read_text(), re.M)), None)
    if path is None:
        sys.exit("missing record")
    text = path.read_text()
    tags_m = re.search(r'^tags:\s*(.*)$', text, re.M)
    tags = json.loads(tags_m.group(1)) if tags_m else []
    if "auto-distilled" not in tags or "probation" not in tags:
        sys.exit("requires both auto-distilled and probation tags")
    dest = root / "_archive" / "knowledges" / path.name
    if dest.exists():
        sys.exit("already exists")
    for key, value in (("status", "archived"), ("archived_at", "2026-11-30")):
        line = key + ': ' + json.dumps(value)
        text, count = re.subn(r'^' + re.escape(key) + r':.*$', lambda _: line, text, count=1, flags=re.M)
        if not count:
            text = text.replace('\n---\n', '\n' + line + '\n---\n', 1)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text)
    path.unlink()
    print(f"Archived knowledge note {sys.argv[2]} to _archive/knowledges/{path.name}")
elif sys.argv[1] == "publish-knowledge":
    text = Path(sys.argv[2]).read_text()
    knowledge = Path(os.environ["VAULT_ROOT"]) / "04_Knowledge"
    dest = knowledge / "concepts" / Path(sys.argv[2]).name
    id_line = re.search(r"^id:.*$", text, re.M).group(0)
    if os.environ.get("ENGINE_STUB_IDSCAN") == "1":
        sys.exit("Publish knowledge failed: check existing knowledge ids: parse 04_Knowledge/broken.md")
    if os.environ.get("ENGINE_STUB_FAIL") == "1":
        sys.exit("Publish knowledge failed: recover: marker already exists")
    if dest.exists() or any(id_line in p.read_text().splitlines() for p in knowledge.rglob("*.md")):
        print(f"Publish knowledge failed: already exists: {dest}", file=sys.stderr)
        sys.exit(8)
    if os.environ.get("ENGINE_STUB_NO_WRITE") != "1":
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
    print("Published knowledge note as " + id_line.split(":", 1)[1].strip().strip('"'))
    sys.exit(int(os.environ.get("ENGINE_STUB_EXIT", "0")))
