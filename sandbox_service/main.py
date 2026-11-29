"""Xrypto sandbox: runs agent-written code against test cases.

Deployed as its own Cloud Run service with no secrets, no database access and
no public access (only the API's service account may call it). Even code that
tries to read the environment or the network finds nothing worth taking.
"""
from fastapi import FastAPI
from pydantic import BaseModel, Field

from sandbox import run_local

app = FastAPI(title="Xrypto Sandbox")


class RunIn(BaseModel):
    code: str = Field(max_length=50_000)
    fn: str = Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    cases: list
    timeout: float = Field(5.0, gt=0, le=10)


@app.post("/run")
def run(r: RunIn):
    return run_local(r.code, r.fn, r.cases, r.timeout)


@app.get("/healthz")
def healthz():
    return {"ok": True}
