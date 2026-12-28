# ===============================================================================
# Fichero:      Dockerfile
# Descripción:  Imagen con el entorno Python del puente MQTT y la IA.
#
# Autor(es):    Máximo Valenciano Álvarez
#               Ignacio Sánchez Santatecla
#               Amadeusz Aparicio Andrzejewki
#               Laura Díaz Molina
#
# Asignatura:   Sistemas informáticos
# Titulación:   Master en internet de las cosas
# Curso:        2026/2027
# Práctica:     Trabajo final
#
# Creado:       25/12/2026
# Modificado:   28/12/2026
# Versión:      1.0
#
# Dependencias: requirements.txt
# Uso:          docker build -t bodega-puente:0.3.0 mqtt-server/docker
# ===============================================================================
# Entorno Python del servidor MQTT de la bodega (puente e IA).
# La imagen lleva SOLO Python y las dependencias. El código (mqtt-server.py) se
# monta en /app desde el clon del repositorio en el servidor:
#   actualizar código  -> git pull + reiniciar el contenedor
#   cambiar requirements.txt -> reconstruir la imagen (subir la versión del tag)
#   docker build -t bodega-puente:0.3.0 mqtt-server/docker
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
