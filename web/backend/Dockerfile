FROM python:3.11-slim

WORKDIR /app

# Build proxies are optional build arguments, never persisted in the image.
# Pass e.g. --build-arg HTTP_PROXY=http://host.docker.internal:7890 to use a proxy;
# the runtime ENV below clears them for the container itself.
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ENV http_proxy=${HTTP_PROXY} https_proxy=${HTTPS_PROXY}

# System libs required by opencv-python-headless
RUN apt-get update && apt-get install -y --no-install-recommends \
    libglib2.0-0 \
    libgl1 \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies (from PyPI via proxy)
COPY web/backend/requirements.txt .
RUN pip install --upgrade pip && pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY . /app

# Install vendored pytdx3 from the checked-in submodule to keep builds reproducible
RUN pip install --no-cache-dir /app/pytdx3

# Clear proxy env for runtime
ENV http_proxy="" https_proxy=""

# Expose port
EXPOSE 8000

# Set Python path to include root
ENV PYTHONPATH=/app

# Run app
CMD ["uvicorn", "web.backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
