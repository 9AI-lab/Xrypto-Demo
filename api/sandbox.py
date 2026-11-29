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
            # Empty environment: untrusted code must never see secrets such as ANTHROPIC_API_KEY or GEMINI_API_KEY.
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


# Checked before any code reaches the sandbox, including an agent's own self-tests. Visitors can
# now write task specs, so a spec could try to talk an agent into network or system calls.
BANNED_IMPORTS = {"os", "subprocess", "socket", "shutil", "requests", "urllib", "http", "ctypes", "pathlib",
                  "sys", "importlib", "multiprocessing", "threading", "asyncio", "ssl", "ftplib", "smtplib",
                  "telnetlib", "pickle", "marshal", "builtins", "signal", "pty", "fcntl", "resource"}
BANNED_NAMES = {"__import__", "eval", "exec", "compile", "open", "globals", "locals", "vars",
                "breakpoint", "__builtins__", "__loader__", "__spec__"}


def policy_violation(code: str) -> str | None:
    import ast
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return f"syntax error: {e}"
    for n in ast.walk(tree):
        mods = ([a.name for a in n.names] if isinstance(n, ast.Import)
                else [n.module or ""] if isinstance(n, ast.ImportFrom) else [])
        for m in mods:
            if m.split(".")[0] in BANNED_IMPORTS:
                return f"import of {m} is not allowed"
        if isinstance(n, ast.Name) and n.id in BANNED_NAMES:
            return f"use of {n.id} is not allowed"
        if isinstance(n, ast.Attribute) and n.attr.startswith("__") and n.attr != "__init__":
            return f"dunder attribute {n.attr} is not allowed"
    return None


def run_cases(code: str, fn: str, cases: list, timeout: float = 5.0) -> dict:
    bad = policy_violation(code)
    if bad:
        return {"error": f"blocked by policy: {bad}"}
    url = os.environ.get("SANDBOX_URL")
    return _run_remote(url, code, fn, cases, timeout) if url else run_local(code, fn, cases, timeout)
