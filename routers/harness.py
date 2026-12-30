"""Routes for the Agent Harness workbench."""
from fastapi import APIRouter
from harness import router as harness_router

router = APIRouter()
router.include_router(harness_router)
