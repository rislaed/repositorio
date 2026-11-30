from aiogram import Router
from .repos import repos_router
from .branches import branches_router
from .settings import settings_router
from .group import group_router


def create_commands_router() -> Router:
	router = Router()
	router.include_router(repos_router)
	router.include_router(branches_router)
	router.include_router(settings_router)
	router.include_router(group_router)
	return router
