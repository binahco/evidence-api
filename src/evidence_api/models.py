from pydantic import BaseModel


class FleetDigest(BaseModel):
    """Veredicto de una página de evidencia: estado en una línea, lo que va bien y lo que vigilar."""

    summary: str
    ok_repos: list[str]
    watch: list[str]