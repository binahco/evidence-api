from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from evidence_api.main import (
    DEFAULT_DATASET,
    build_client,
    create_app,
    discover_fleet,
    judge_for,
    matrix_panel,
    render_evidence_api,
)
from fastapi.testclient import TestClient
from llm_client.provider import ProviderRequest, ProviderResponse
from test_kit import EvalDataset, run as run_evalset

STUB_TEXT = (
    '{"summary": "flota en verde", "ok_repos": ["commit-cli", "release-scribe"], "watch": []}'
)

sin_flota = pytest.mark.skipif(len(discover_fleet()) < 9, reason="sin la flota local (CI)")


class StubProvider:
    name = "stub"

    def __init__(self, text: str | None = None) -> None:
        self.text = text or STUB_TEXT
        self.calls = 0

    def complete(self, request: ProviderRequest) -> ProviderResponse:
        self.calls += 1
        self.last_request = request
        return ProviderResponse(text=self.text, model=request.model)

    def stream(self, request: ProviderRequest) -> list[str]:
        self.calls += 1
        return [self.text]


class FakeClock:
    def __init__(self, tick: float = 0.0) -> None:
        self._tick = tick

    def monotonic(self) -> float:
        return self._tick

    def sleep(self, seconds: float) -> None:
        self._tick += seconds

    def now(self) -> datetime:
        return datetime(2026, 10, 15, 8, 0, 0)


def test_evidence_es_html_con_matriz() -> None:
    app = create_app(provider=StubProvider(), spans_dir=Path("/nonexistent"))
    with TestClient(app) as client:
        body = client.get("/evidence").text
    assert "<title>llm-dev-core · página de evidencia</title>" in body
    assert "consumidores" in body


@sin_flota
def test_status_devuelve_la_matriz_en_json() -> None:
    app = create_app(provider=StubProvider(), spans_dir=Path("/nonexistent"))
    with TestClient(app) as client:
        payload = client.get("/fleet/status").json()
    assert "weeks" in payload and "repo_count" in payload
    assert payload["repo_count"] >= 9
    assert any(row["repo"] == "evidence-api" for row in payload["weeks"])
    evidence = next(row for row in payload["weeks"] if row["repo"] == "evidence-api")
    assert evidence["reuse_pct"] >= 70


@sin_flota
def test_health_anuncia_la_flota() -> None:
    app = create_app(provider=StubProvider(), spans_dir=Path("/nonexistent"))
    with TestClient(app) as client:
        health = client.get("/health").json()
    assert health["status"] == "ok"
    assert health["fleet"] >= 9


def test_digest_devuelve_veredicto_validado() -> None:
    stub = StubProvider()
    app = create_app(provider=stub, spans_dir=Path("/nonexistent"))
    with TestClient(app) as client:
        payload = client.get("/fleet/digest").json()
    assert payload["summary"] == "flota en verde"
    assert payload["ok_repos"] == ["commit-cli", "release-scribe"]
    assert stub.calls == 1
    assert [m["role"] for m in stub.last_request.messages] == ["system", "user"]
    user = stub.last_request.messages[-1]["content"]
    assert "Día:" in user and "Matriz de evidencia" in user


def test_digest_invalido_es_502() -> None:
    stub = StubProvider(text='{"summary": "rotas"}')
    app = create_app(provider=stub, spans_dir=Path("/nonexistent"))
    with TestClient(app) as client:
        response = client.get("/fleet/digest")
    assert response.status_code == 502
    assert response.json()["error"] == "digest_invalido"


def test_el_renderer_redacta_contenido_externo() -> None:
    secret = "ghp_abcdefghijklmnopqrstuvwxyz123456"
    messages = render_evidence_api(
        "fleet-digest-generator",
        "0.1.0",
        {
            "date": "2026-10-15",
            "repos": "10",
            "evals": "14/14",
            "cost": "$0.0000",
            "panel": secret,
        },
    )
    user = messages[-1]["content"]
    assert "ghp_abcdefghijklmnopqrstuvwxyz123456" not in user
    assert "[REDACTED:" in user


def test_panel_cubre_la_matriz(tmp_path: Path) -> None:
    from ci_pack.metrics import WeekRow, EvidenceReport

    report = EvidenceReport(
        weeks=[
            WeekRow(
                repo="commit-cli",
                week=2,
                core_version="0.3.0",
                reuse_pct=100,
                reused_modules=["llm-client"],
                prompts=1,
                prompts_with_eval=1,
                calls=42,
                cost_usd=0.0,
            )
        ]
    )
    panel = matrix_panel(report)
    assert "commit-cli · sem 2 · core 0.3.0 · reuso 100%" in panel
    assert "1/1" in panel


@pytest.mark.parametrize(
    ("calls", "cassette_calls", "cost_explained", "esperado"),
    [
        (2, 0, True, "$0.0000 (span)"),
        (0, 3, True, "$0.0000 (cassette)"),
        (0, 3, False, "$? (modelo fuera de la tabla de precios)"),
        (0, 0, True, "sin datos de llamada"),
    ],
)
def test_panel_rotula_la_procedencia_del_costo(
    calls: int, cassette_calls: int, cost_explained: bool, esperado: str
) -> None:
    from ci_pack.metrics import WeekRow, EvidenceReport

    row = WeekRow(
        repo="commit-cli",
        week=2,
        core_version="1.5.0",
        reuse_pct=70,
        reused_modules=["llm-client"],
        prompts=1,
        prompts_with_eval=1,
        calls=calls,
        cost_usd=0.0,
        cassette_calls=cassette_calls,
        cost_explained=cost_explained,
    )
    assert matrix_panel(EvidenceReport(weeks=[row])).endswith(esperado)


def test_el_judge_evoluciona_el_dataset_completo() -> None:
    dataset = EvalDataset.from_jsonl(DEFAULT_DATASET)
    stub = StubProvider()
    client = build_client(stub, clock=FakeClock())["client"]
    out = run_evalset(dataset, judge_for(client), mode="full", threshold=1.0)
    assert out.total == 3
    assert out.passed == 3