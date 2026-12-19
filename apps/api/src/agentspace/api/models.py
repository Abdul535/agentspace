"""HTTP route for the model catalog the web app's picker shows (ADR-005)."""

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from agentspace.ai.catalog import CatalogError, ModelInfo, offered_models
from agentspace.api.deps import CatalogDep, SettingsDep

router = APIRouter(prefix="/models", tags=["models"])


class ModelCatalog(BaseModel):
    """Every model we know the facts of, and which of them the pickers offer."""

    default_model: str
    """The model new sessions get."""
    offered: list[str]
    """Model ids to choose from, in the order to show them: Anthropic's only, for now (ADR-071)."""
    models: list[ModelInfo]
    """All tool-capable models by name, so a chat still on one no longer offered keeps its name and window size."""


@router.get("")
async def list_models(catalog: CatalogDep, settings: SettingsDep) -> ModelCatalog:
    """The catalog; 502 when OpenRouter can't be reached and nothing is cached."""
    try:
        models = await catalog.models()
    except CatalogError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc
    offered = offered_models(models, settings.favorite_models)
    return ModelCatalog(default_model=settings.default_model, offered=offered, models=models)
