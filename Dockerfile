FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN groupadd --system --gid 10001 app && useradd --system --uid 10001 --gid app --no-create-home app

WORKDIR /app

# Layer 1: the dependencies. They are read out of pyproject.toml (tomllib is in the standard library of 3.11+) and installed with the
# versions pinned in constraints.txt, so a rebuild gives the same versions and a change in src/ does not reinstall them.
COPY pyproject.toml constraints.txt ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > requirements.txt \
    && pip install -r requirements.txt -c constraints.txt \
    && rm requirements.txt

# Layer 2: the package itself, without touching the dependencies again.
# pyproject.toml names README.md as the readme, so the package cannot be built without it.
# alembic.ini and src/ stay in /app so that `alembic upgrade head` (the compose `migrate` service) finds its script_location from here;
# scripts/ is there so that an operator can run scripts/add_service.py inside the container.
COPY README.md alembic.ini ./
COPY src ./src
COPY scripts ./scripts
RUN pip install --no-deps -c constraints.txt .

USER app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]

CMD ["uvicorn", "translation_service.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-graceful-shutdown", "125"]
