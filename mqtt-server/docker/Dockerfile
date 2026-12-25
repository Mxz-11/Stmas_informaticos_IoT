# Entorno Python del servidor MQTT de la bodega (puente y, más adelante, IA).
# La imagen lleva SOLO Python y las dependencias. El código (puente.py) se
# monta en /app desde el clon del repositorio en el servidor:
#   actualizar código  -> git pull + reiniciar el contenedor
#   cambiar requirements.txt -> reconstruir la imagen (subir la versión del tag)
FROM python:3.14.11-slim-trixie

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

# Usuario sin privilegios
RUN useradd --system --uid 10001 puente
USER puente

WORKDIR /app
# Logs al momento en `docker logs`; sin __pycache__ (el código se monta en solo lectura)
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
CMD ["python", "/app/mqtt-server.py"]
