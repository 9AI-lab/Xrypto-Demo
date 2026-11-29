"""Run untrusted Python against test cases.

SANDBOX_URL set   -> send the code to the separate sandbox service (production).
                     That service holds no secrets and can only be called by the API.
SANDBOX_URL unset -> run it in a local subprocess with an empty environment.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HARNESS = '''
import json
res = []
for inp, exp in CASES:
    try:
        got = FN(inp)
        res.append([inp, exp, got, got == exp])
    except Exception as e:
        got = "raises " + type(e).__name__
        res.append([inp, exp, got, got == exp])
print("@@RESULTS@@" + json.dumps(res, default=repr))
'''


def run_local(code: str, fn: str, cases: list, timeout: float = 5.0) -> dict:
    """Returns {"results": [[input, expected, got, ok], ...]} or {"error": "..."}."""
    script = code + "\n\nCASES = " + repr(cases) + "\nFN = " + fn + "\n" + HARNESS
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "run.py"
        p.write_text(script)
        try:
            # Empty environment: untrusted code must never see secrets such as ANTHROPIC_API_KEY.
            r = subprocess.run([sys.executable, "-I", str(p)], capture_output=True,
                               text=True, timeout=timeout, cwd=tmp, env={})
        except subprocess.TimeoutExpired:
            return {"error": f"timed out after {timeout}s"}
    if "@@RESULTS@@" not in r.stdout:
        return {"error": (r.stderr or r.stdout).strip()[-800:] or "no output"}
    return {"results": json.loads(r.stdout.split("@@RESULTS@@", 1)[1])}


def _run_remote(url: str, code: str, fn: str, cases: list, timeout: float) -> dict:
    import httpx
    import google.auth.transport.requests
    import google.oauth2.id_token
    try:
        headers = {}
        if os.environ.get("SANDBOX_NO_AUTH") != "1":  # local testing only
            token = google.oauth2.id_token.fetch_id_token(google.auth.transport.requests.Request(), url)
            headers["Authorization"] = f"Bearer {token}"
        r = httpx.post(url.rstrip("/") + "/run", json={"code": code, "fn": fn, "cases": cases, "timeout": timeout},
                       headers=headers, timeout=timeout + 15)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        return {"error": f"sandbox unavailable: {type(e).__name__}: {e}"[:300]}


def run_cases(code: str, fn: str, cases: list, timeout: float = 5.0) -> dict:
    url = os.environ.get("SANDBOX_URL")
    return _run_remote(url, code, fn, cases, timeout) if url else run_local(code, fn, cases, timeout)
