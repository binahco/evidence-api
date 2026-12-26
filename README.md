# evidence-api

Dashboard vivo de la flota (semana 11): la evidencia de `ARCHITECTURE.md` §10.1
dejó de ser un archivo que se regenera y pasó a ser un **URL servido en vivo**,
derivado de los manifiestos de los consumidores y sus spans. Un único LLM en toda
la superficie: el **veredicto de la flota** (`fleet-digest-v1`), que nace evaluado.

## Demo

```bash
uv sync
uv run evidence-api status   # matriz por-repo, sin LLM
# flota: 22 consumidores
# - commit-cli · sem 2 · core 0.3.0 · reuso 55% · evals 1/1 · llamadas 0 span/3 cassette · $0.0000 (cassette)
# - ... · evidence-api · sem 11 · core 1.5.0 · reuso 70% · evals 1/1 · llamadas 0 span/4 cassette · $0.0000 (cassette)
```

El costo se rotula con su procedencia: `(span)` viene de un span instrumentado,
`(cassette)` de una grabación cuyo modelo está en la tabla de precios (su 0 es un
precio medido) y `$? (modelo fuera de la tabla de precios)` cuando no se puede
saber. Un `$0.0000` a secas confundía las tres cosas.

Por HTTP (FastAPI sobre `web-api-base`):

```bash
uv run uvicorn evidence_api.main:app     # app = create_app(provider=OpenCodeCLI(...))
curl -s localhost:8000/evidence        # página de evidencia en vivo (HTML, ci-pack)
curl -s localhost:8000/fleet/status    # JSON por-repo (sem/core/reuso/evals/llamadas/costo)
curl -s localhost:8000/fleet/digest    # veredicto LLM validado (fleet-digest-v1), cacheado por día
```

## Cómo funciona

```
GET /evidence        report ← collect(../*/core-consumer.yml, spans) → render(report) HTML
GET /fleet/status    report.to_plain()  # JSON: matriz + derivadas (reuso ≥ 70%, evals, costo)
GET /fleet/digest    client.complete(fleet-digest-generator) validado contra fleet-digest-v1
                     panel de la matriz SANITIZADO con secure-base + caché TTL diario por request
```

- La flota se **descubre**, no se lista: todo `../*` con `core-consumer.yml`.
- Los spans de costo vienen de `../llm-dev-core/docs/metrics/spans` si existen.
- El digest ve la **matriz** (repos · sem · core · reuso · evals · costo), nunca un prompt
  crudo: el LLM solo decide el veredicto; los números vienen de `ci-pack`.
- Factor de reutilización en la demo (55% en los legacy) es el valor real de manifiestos
  previos a D9; la matriz los muestra sin maquillar.

## Recicla de

| Módulo | Uso |
|---|---|
| `web-api-base` | FastAPI, `/health`, errores uniformes (429/422/502), endpoint `/llm` genérico |
| `ci-pack` | `metrics.collect`/`render`: la página de evidencia y su fuente de verdad |
| `llm-client` | la llamada del digest (retry + reparación + span de 20 campos) |
| `schema-validate` | la salida del digest valida contra `fleet-digest-v1` o 502 |
| `test-kit` | el prompt nace evaluado: dataset congelado + replay determinista (D4) |
| `secure-base` | el contenido (matriz) se redacta antes de que cruce al proveedor |
| `cache-ratelimit` | caché TTL diario + token bucket por delante del proveedor |

## Limitaciones

- `ci-scribe` audita (POST `/fleet/audit`) y regenera el archivo; `evidence-api`
  **sirve en vivo** la misma página que `ci-scribe` escribe — no re-audita.
- Reutilización y cobertura salen del manifiesto y de los spans locales: el estado
  de los CI remotos (naranja/verde por workflow) no entra aún en la matriz.
- El digest se cachea por día (fecha en las variables): el mismo día no re-paga.

## Roadmap

- [x] Página de evidencia en vivo (GET `/evidence`) con `ci-pack` (sem. 11)
- [x] Estado por-repo en JSON y digest LLM validado del estado de la flota (sem. 11)
- [ ] Estado de CI remoto por workflow en la matriz (`cost-obs`, sem. 39)
- [ ] Autenticación y rate-limit por cliente (`auth-base`, sem. 25)