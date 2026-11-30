FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
	libcairo2 \
	libcairo2-dev \
	libfontconfig1 \
	pkg-config \
	gcc \
	&& rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
RUN pip install --no-cache-dir pdm \
	&& pdm config python.use_venv false \
	&& pdm install --prod --no-lock --no-self

COPY repositorio/ ./repositorio/

EXPOSE 8420

CMD ["pdm", "run", "python", "-m", "repositorio"]
