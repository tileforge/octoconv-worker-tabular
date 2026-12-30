FROM python:3.12-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libseccomp2 libstdc++6 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt && pip check
COPY schema/ schema/
COPY src/ src/
ENV PYTHONPATH=/app/src HOME=/tmp
USER nobody
ENTRYPOINT ["python", "-m", "octoconv_worker_tabular"]
