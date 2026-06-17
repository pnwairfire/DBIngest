FROM python:3.11-slim

# Install system dependencies and Microsoft SQL ODBC Driver 18
RUN apt-get update && apt-get install -y curl gnupg unixodbc-dev g++ \
    && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
    && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list > /etc/apt/sources.list.d/mssql-release.list \
    && apt-get update \
    && ACCEPT_EULA=Y apt-get install -y msodbcsql18 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirements and install
COPY DBIngest/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code and data files
COPY DBIngest /app/DBIngest
COPY DB/data /app/DB/data

WORKDIR /app/DBIngest
ENTRYPOINT ["python", "insert_airnow_2025.py"]
