# Imagen de la API + dashboard (sirve también para Render, Railway o cualquier PaaS con Docker)
FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bikedemand ./bikedemand
COPY models ./models
# live/ es opcional en la imagen: en producción la API lee LIVE_BASE_URL (rama live-data)
COPY live ./live
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"
CMD ["sh", "-c", "uvicorn bikedemand.api.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
