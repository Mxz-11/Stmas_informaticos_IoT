"""Puente mínimo MQTT -> InfluxDB 3 para la bodega.

Se suscribe a bodega/+/+/telemetria y escribe cada mensaje como una fila
de la tabla INFLUX_TABLE (por defecto `fermentacion`). Sustituye a Telegraf mientras desarrollamos.
"""
import json
import logging
import os
import time

import paho.mqtt.client as mqtt
from influxdb_client_3 import InfluxDBClient3, Point

# --- Configuración ---------------------------------------------------------
INFLUX_URL = os.environ.get("INFLUX_URL", "http://192.168.100.2:8181")
INFLUX_TOKEN = os.environ["INFLUX_TOKEN"]
INFLUX_DB = os.environ.get("INFLUX_DB", "bodega_iot")

MQTT_HOST = os.environ.get("MQTT_HOST", "localhost")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ["MQTT_USER"]
MQTT_PASS = os.environ["MQTT_PASS"]
TOPIC = "bodega/+/+/telemetria"

TABLA = os.environ.get("INFLUX_TABLE", "fermentacion")
CAMPOS = ("temperatura", "humedad", "angulo_servo", "consigna")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("puente")


def a_punto(topic, payload):
    """Convierte un mensaje MQTT en un Point. Lanza ValueError si no vale."""
    partes = topic.split("/")
    if len(partes) != 4:
        raise ValueError(f"topic inesperado: {topic}")
    _, planta, tanque, _ = partes

    datos = json.loads(payload)
    variedad = str(datos.get("variedad", "desconocida")).lower()

    punto = (
        Point(TABLA)
        .tag("planta", planta)
        .tag("tanque", tanque)
        .tag("variedad", variedad)
    )
    n_campos = 0
    for campo in CAMPOS:
        if campo in datos:
            # Siempre float: InfluxDB 3 fija el tipo en la primera escritura
            punto.field(campo, float(datos[campo]))
            n_campos += 1
    if n_campos == 0:
        raise ValueError("el mensaje no trae ningún campo numérico")

    # Timestamp en ns al recibir, para no pisar puntos de la misma serie
    return punto.time(time.time_ns())


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        log.error("Conexión MQTT rechazada: %s", reason_code)
        return
    # Suscribirse aquí hace que se repita tras cada reconexión
    client.subscribe(TOPIC, qos=0)
    log.info("Conectado a %s:%s, suscrito a %s", MQTT_HOST, MQTT_PORT, TOPIC)


def on_disconnect(client, userdata, flags, reason_code, properties):
    log.warning("Desconectado del broker (%s); paho reintentará", reason_code)


def on_message(client, userdata, msg):
    influx = userdata["influx"]
    try:
        punto = a_punto(msg.topic, msg.payload)
    except (ValueError, TypeError) as e:  # json.JSONDecodeError es ValueError
        log.warning("Descartado %s: %s", msg.topic, e)
        return
    try:
        influx.write(record=punto)
        log.info("OK %s", punto.to_line_protocol())
    except Exception as e:
        log.error("Error escribiendo en InfluxDB: %s", e)


def main():
    influx = InfluxDBClient3(host=INFLUX_URL, database=INFLUX_DB, token=INFLUX_TOKEN)

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=os.environ.get("MQTT_CLIENT_ID", "puente-influx"),
        userdata={"influx": influx},
    )
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    log.info("Broker %s:%s → InfluxDB %s, bd=%s, tabla=%s",
             MQTT_HOST, MQTT_PORT, INFLUX_URL, INFLUX_DB, TABLA)
    try:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=30)
        except OSError as e:
            log.error("No se puede abrir conexión con el broker %s:%s (%s). "
                      "¿MQTT_HOST correcto y .env recargado?", MQTT_HOST, MQTT_PORT, e)
            return
        client.loop_forever()
    except KeyboardInterrupt:
        log.info("Parando…")
    finally:
        client.disconnect()
        influx.close()


if __name__ == "__main__":
    main()
