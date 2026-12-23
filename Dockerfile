FROM python:3.11-slim

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /uvx /bin/

# Install system dependencies, AWS RDS CA bundle, and Microsoft SQL ODBC Driver 18
RUN apt-get update && apt-get install -y ca-certificates curl gnupg unixodbc-dev g++ \
    && curl -fsSL https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem -o /usr/local/share/ca-certificates/aws-rds-global-bundle.crt \
    && update-ca-certificates \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list > /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y msodbcsql18 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

WORKDIR /app/DBIngest
ENV PYTHONUNBUFFERED=1

# Copy pyproject.toml + uv.lock and install runtime dependencies with uv
COPY DBIngest/pyproject.toml DBIngest/uv.lock ./
RUN uv sync --no-dev --frozen

# Copy source code and schema init scripts (datasets are streamed from S3 at runtime)
COPY DBIngest /app/DBIngest
COPY DB/mssql/db_init.sql /app/DB/mssql/db_init.sql
COPY DB/mssql/build /app/DB/mssql/build

RUN chown -R appuser:appuser /app
USER appuser

CMD ["uv", "run", "--no-dev", "--offline", "python", "ingest_airnow.py"]
