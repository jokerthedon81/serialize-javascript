from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.database import engine


@asynccontextmanager
async async def lifespan(app: FastAPI):
    yield


app = FastAPI(title="JOKER CI/CD Engine", version="0.1.0", lifespan=lifespan)
