from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import date
from pathlib import Path

import yaml
from cache_ratelimit import CachedProvider, RateLimiter, RealClock, ThrottledProvider
from ci_pack.metrics import EvidenceReport, collect, render
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from llm_client import CompletionRequest, CompletionResult, LlmClient, ReplayProvider, Span
from llm_client.providers.opencode_cli import OpenCodeCLI
from schema_validate import SchemaRegistry
from secure_base import sanitize_for_prompt
from test_kit import EvalCase, EvalDataset, run
from web_api_base import LLMHTTPError, create_app as make_web_app

from .models import FleetDigest

DEFAULT_MODEL = "opencode/big-pickle"
SCHEMA_ID = "fleet-digest-v1"
PROMPT_ID = "fleet-digest-generator"
ROOT = Path(__file__).resolve().parents[2]
PROMPT_DIR = ROOT / "prompts"
DEFAULT_PROMPT = PROMPT_DIR / "fleet-digest-generator.md"
DEFAULT_DATASET = ROOT / "evals" / "fleet-digest.jsonl"
DEFAULT_SPANS = ROOT.parent / "llm-dev-core" / "docs" / "metrics" / "spans"
TTL_DAILY = 86400.0


def load_prompt(path: Path) -> tuple[str, str, str, Path]:
    text = path.read_text()
    if not text.startswith("---"):
        raise SystemExit(f"{path}: falta frontmatter")
    _, frontmatter, body = text.split("---", 2)
    data = yaml.safe_load(frontmatter)
    eval_path = ROOT / data["eval"] if not Path(data["eval"]).is_absolute() else Path(data["eval"])
    return data["id"], data["version"], body.strip(), eval_path


def render_evidence_api(prompt_id: str, prompt_version: str, variables: dict) -> list[dict]:
    """Templado para `fleet-digest-generator`; el contenido (matriz) entra sanitizado
    con `secure-base` antes de que cruce al proveedor."""
    if prompt_id == PROMPT_ID:
        _, _, body, _ = load_prompt(DEFAULT_PROMPT)
        system_part = body.split("## Sistema\n", 1)[1].split("## Usuario\n", 1)[0].strip()
        user_template = body.split("## Usuario\n", 1)[1].strip()
        user_raw = user_template.format(**variables)
        return [
            {"role": "system", "content": system_part},
            {"role": "user", "content": sanitize_for_prompt(user_raw).text},
        ]
    payload = {"prompt_id": prompt_id, "prompt_version": prompt_version, "variables": variables}
    return [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]


def build_emitter(span_file: Path | None):
    def emit(span: Span, _result) -> None:
        if span_file is not None:
            with span_file.open("a") as handle:
                handle.write(span.as_jsonl() + "\n")
        else:
            sys.stderr.write(span.as_jsonl() + "\n")

    return emit


def build_client(inner_provider, *, clock=None, span_file=None) -> dict:
    clock = RealClock() if clock is None else clock
    cached = CachedProvider(inner_provider, ttl_seconds=TTL_DAILY, clock=clock)
    limiter = RateLimiter(rpm=120, burst=20, clock=clock)
    provider = ThrottledProvider(cached, limiter)
    registry = SchemaRegistry()
    registry.register(SCHEMA_ID, FleetDigest)
    client = LlmClient(
        provider,
        consumer_repo="evidence-api",
        model_aliases={"fast": DEFAULT_MODEL},
        renderer=render_evidence_api,
        validator=registry.make_validator(SCHEMA_ID),
        emitter=build_emitter(span_file),
        repair_cap=3,
    )
    return {"client": client, "cached": cached, "limiter": limiter}


def discover_fleet() -> list[Path]:
    """Consumidores del repositorio de trabajo: todo `../*` con `core-consumer.yml`."""
    return sorted(
        p for p in ROOT.parent.iterdir() if p.is_dir() and (p / "core-consumer.yml").is_file()
    )


def fleet_report(spans_dir: Path | None = None) -> EvidenceReport:
    spans = DEFAULT_SPANS if spans_dir is None else spans_dir
    return collect(discover_fleet(), spans if spans.exists() else None)


def matrix_panel(report: EvidenceReport) -> str:
    """Una línea por repo. El costo distingue medido de desconocido.

    Antes imprimía `$0.0000` para todo, lo que hacía indistinguible una llamada que
    costó cero de un repo del que no se sabe el costo. Ahora el 0 viene con su
    procedencia: spans, cassette con modelo en la tabla de precios, o `?`.
    """
    lines = []
    for row in report.weeks:
        if row.calls:
            costo = f"${row.cost_usd:.4f} (span)"
        elif row.cassette_calls and row.cost_explained:
            costo = f"${row.cost_usd:.4f} (cassette)"
        elif row.cassette_calls:
            costo = "$? (modelo fuera de la tabla de precios)"
        else:
            costo = "sin datos de llamada"
        lines.append(
            f"- {row.repo} · sem {row.week} · core {row.core_version} · reuso {row.reuse_pct}% · "
            f"evals {row.prompts_with_eval}/{row.prompts} · llamadas {row.calls} span/"
            f"{row.cassette_calls} cassette · {costo}"
        )
    return "\n".join(lines) or "(sin repos consumidores)"


def digest_request(report: EvidenceReport) -> CompletionRequest:
    return CompletionRequest(
        prompt_id=PROMPT_ID,
        prompt_version="0.1.0",
        variables={
            "date": date.today().isoformat(),
            "repos": str(report.repo_count),
            "evals": f"{report.prompts_with_eval}/{report.prompt_count}",
            "cost": f"${report.total_cost_usd:.4f}",
            "panel": matrix_panel(report),
        },
        model_alias="fast",
        response_schema=SCHEMA_ID,
        tags=["evidence-api", "week-11"],
    )


def create_app(
    *,
    provider,
    spans_dir: Path | None = None,
    title: str = "evidence-api",
    version: str = "0.1.0",
) -> FastAPI:
    """App FastAPI: la evidencia de `ci-pack` servida en vivo + estado por-repo + digest LLM."""
    client = build_client(provider)["client"]
    report = fleet_report(spans_dir)
    app = make_web_app(title, version, client=client, health_extra={"week": 11, "fleet": report.repo_count})

    @app.get("/evidence", tags=["fleet"])
    async def evidence():
        return HTMLResponse(render(fleet_report(spans_dir)))

    @app.get("/fleet/status", tags=["fleet"])
    async def fleet_status():
        return fleet_report(spans_dir).to_plain()

    @app.get("/fleet/digest", tags=["fleet"])
    async def fleet_digest():
        result = client.complete(digest_request(fleet_report(spans_dir)))
        if not result.validation.ok:
            raise LLMHTTPError(502, "digest_invalido", detail=result.validation.errors)
        return result.parsed.model_dump()

    return app


app = create_app(provider=OpenCodeCLI(DEFAULT_MODEL))


def judge_for(client: LlmClient) -> Callable[[EvalCase], CompletionResult]:
    def judge(case: EvalCase) -> CompletionResult:
        return client.complete(
            CompletionRequest(
                prompt_id=case.prompt_id,
                prompt_version=case.prompt_version,
                variables=case.input,
                model_alias="fast",
                response_schema=SCHEMA_ID,
                tags=["evidence-api", "week-11"],
            )
        )

    return judge


def run_replay_check() -> int:
    dataset = EvalDataset.from_jsonl(DEFAULT_DATASET)
    provider = ReplayProvider(ROOT / "cassettes", record=False)
    client = build_client(provider)["client"]
    report = run(dataset, judge_for(client), mode="full", threshold=1.0)
    print(f"replay: pass={report.passed}/{report.total} threshold_ok={report.threshold_ok}")
    return 0 if report.threshold_ok else 1


def run_record() -> int:
    dataset = EvalDataset.from_jsonl(DEFAULT_DATASET)
    provider = ReplayProvider(ROOT / "cassettes", record=True, inner=OpenCodeCLI(DEFAULT_MODEL))
    client = build_client(provider)["client"]
    report = run(dataset, judge_for(client), mode="full", threshold=1.0)
    print(f"grabadas {len(dataset.cases)} respuestas; pass={report.passed}/{report.total}")
    return 0 if report.threshold_ok else 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="evidence-api: dashboard de la flota (semana 11).")
    parser.add_argument(
        "command",
        nargs="?",
        default="status",
        choices=["status", "replay-check", "record"],
        help="status imprime la matriz de la flota; replay-check/record usan la cinta (D4).",
    )
    args = parser.parse_args(argv)

    if args.command == "status":
        print(f"flota: {fleet_report().repo_count} consumidores")
        print(matrix_panel(fleet_report()))
        return

    raise SystemExit(run_record() if args.command == "record" else run_replay_check())


if __name__ == "__main__":
    main()