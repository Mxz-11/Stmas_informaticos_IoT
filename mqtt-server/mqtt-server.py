"""
===============================================================================
Fichero:      mqtt-server.py
Descripción:  Puente MQTT -> InfluxDB 3 para la bodega, con IA de control de
              temperatura. Con cada mensaje de bodega/+/+/telemetria:
                1. Escribe la lectura en la tabla `fermentacion`.
                2. La pasa por la IA de su tanque (ia_deposito.py) y escribe
                   el resultado en la tabla `ia`.
                3. Solo si IA_CONTROL=true, publica {"angulo": N} en
                   bodega/{planta}/{tanque}/servo/orden.
              Un fallo de la IA nunca impide guardar la telemetría.

Autor(es):    Máximo Valenciano Álvarez
              Ignacio Sánchez Santatecla
              Amadeusz Aparicio Andrzejewki 
              Laura Díaz Molina

Asignatura:   Sistemas informáticos
Titulación:   Master en internet de las cosas
Curso:        2026/2027
Práctica:     Trabajo final

Creado:       28/12/2026
Modificado:   28/12/2026
Versión:      1.0

Python:       3.x
Dependencias: paho-mqtt, influxdb3-python, river (docker/requirements.txt)
Uso:          python mqtt-server.py
              (necesita las variables INFLUX_TOKEN, MQTT_USER y MQTT_PASS)
===============================================================================
"""
import json
import logging
import math
import os
import queue
import signal
import threading
import time

import paho.mqtt.client as mqtt
from influxdb_client_3 import InfluxDBClient3, Point

from ia_deposito import IADeposito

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

# IA
TABLA_IA = os.environ.get("INFLUX_TABLE_IA", "ia")
CONTROL = os.environ.get("IA_CONTROL", "false").strip().lower() == "true"
MODELOS_DIR = os.environ.get("MODELOS_DIR", "modelos")
GUARDAR_CADA = 100      # lecturas entre copias del modelo en disco
RANGOS = {              # fuera de aquí el valor es imposible: fallo del sensor
    "temperatura": (-10, 60),
    "humedad": (0, 100),
    "angulo_servo": (0, 180),
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("puente")


def a_punto(topic, payload, ahora_ns):
    """Convierte un mensaje MQTT en un Point. Lanza ValueError si no vale."""
    partes = topic.split("/")
    if len(partes) != 4:
        raise ValueError(f"topic inesperado: {topic}")
    _, planta, tanque, _ = partes

    datos = json.loads(payload)
    if not isinstance(datos, dict):
        raise ValueError("el JSON no es un objeto")
    variedad = str(datos.get("variedad", "desconocida")).lower()

    punto = (Point(TABLA).tag("planta", planta).tag("tanque", tanque).tag("variedad", variedad))
    n_campos = 0
    for campo in CAMPOS:
        if campo in datos:
            # Siempre float: InfluxDB 3 fija el tipo en la primera escritura
            punto.field(campo, float(datos[campo]))
            n_campos += 1
    if n_campos == 0:
        raise ValueError("el mensaje no trae ningún campo numérico")

    # Timestamp en ns al recibir, para no pisar puntos de la misma serie
    return punto.time(ahora_ns)


class Escritor:
    """Escribe en InfluxDB desde otro hilo.

    Paho no envía la orden del servo hasta que on_message termina: si se escribiera
    ahí, un InfluxDB lento retrasaría las órdenes de todos los tanques.
    """

    def __init__(self, influx, maximo=1000):
        self.influx, self.cola = influx, queue.Queue(maximo)
        self.hilo = threading.Thread(target=self._bucle, daemon=True)
        self.hilo.start()

    def write(self, record):
        try:
            self.cola.put_nowait(record)
        except queue.Full:
            raise RuntimeError("cola llena, se pierde el punto") from None

    def _bucle(self):
        while (punto := self.cola.get()) is not None:
            try:
                self.influx.write(record=punto)
                log.info("OK %s", punto.to_line_protocol())
            except Exception as e:
                log.error("Error escribiendo en InfluxDB: %s", e)

    def cerrar(self, espera=5):
        """Da unos segundos a lo que quede en la cola antes de salir."""
        try:
            self.cola.put_nowait(None)
        except queue.Full:
            log.warning("Se sale con la cola de InfluxDB llena")
            return
        self.hilo.join(espera)


# --- IA --------------------------------------------------------------------
def validar_ia(payload):
    """Devuelve (temperatura, humedad, angulo_servo, variedad) o lanza ValueError.

    Es más estricta que a_punto: la IA necesita los cuatro datos y que sean creíbles.
    """
    datos = json.loads(payload)
    valores = []
    for campo, (minimo, maximo) in RANGOS.items():
        v = datos.get(campo)
        # bool cuenta como int en Python; NaN e infinito no pasan la comparación
        if type(v) not in (int, float) or not minimo <= v <= maximo:
            raise ValueError(f"{campo} ausente o no válido: {v!r}")
        valores.append(float(v))
    variedad = datos.get("variedad")
    if not isinstance(variedad, str) or not variedad.strip():
        raise ValueError("variedad ausente o no válida")
    return *valores, variedad


def fichero_modelo(clave):
    # "+" no puede aparecer en un topic: dos tanques nunca comparten fichero
    return os.path.join(MODELOS_DIR, "+".join(clave) + ".pkl")


def guardar_modelo(clave, ia):
    try:
        os.makedirs(MODELOS_DIR, exist_ok=True)
        ia.guardar(fichero_modelo(clave))
    except Exception as e:
        log.error("No se pudo guardar el modelo de %s: %s", clave, e)


def aplicar_ia(client, tanques, topic, payload, ahora_ns):
    """Pasa la lectura por la IA de su tanque, publica la orden y devuelve el Point."""
    _, planta, tanque, _ = topic.split("/")
    t, h, servo, variedad = validar_ia(payload)

    clave = (planta, tanque)
    if clave not in tanques:
        tanques[clave] = IADeposito.cargar(fichero_modelo(clave))
    ia = tanques[clave]
    r = ia.procesar(t, h, servo, variedad, ahora_ns / 1e9)

    if r["angulo_orden"] is None:
        log.warning("%s/%s: variedad desconocida (%s), no se controla", planta, tanque, variedad)
    elif CONTROL:
        client.publish(f"bodega/{planta}/{tanque}/servo/orden", json.dumps({"angulo": r["angulo_orden"]}), qos=1, retain=False)

    if ia.n % GUARDAR_CADA == 0:
        guardar_modelo(clave, ia)

    # Mismos tags y misma hora que en a_punto, para poder cruzar las dos tablas
    punto = (Point(TABLA_IA).tag("planta", planta).tag("tanque", tanque).tag("variedad", variedad.lower()).time(ahora_ns))
    for campo, valor in r.items():
        if valor is not None and math.isfinite(valor):
            punto.field(campo, float(valor))
    return punto


def on_connect(client, userdata, flags, reason_code, properties):
    if reason_code.is_failure:
        log.error("Conexión MQTT rechazada: %s", reason_code)
        return
    # Suscribirse aquí hace que se repita tras cada reconexión
    client.subscribe(TOPIC, qos=0)
    log.info("Conectado a %s:%s, suscrito a %s (IA_CONTROL=%s)", MQTT_HOST, MQTT_PORT, TOPIC, CONTROL)


def on_connect_fail(client, userdata):
    log.error("No se puede abrir conexión con el broker %s:%s; se reintentará. " "¿MQTT_HOST correcto y .env recargado?", MQTT_HOST, MQTT_PORT)


def on_disconnect(client, userdata, flags, reason_code, properties):
    log.warning("Desconectado del broker (%s); paho reintentará", reason_code)


def on_message(client, userdata, msg):
    ahora_ns = time.time_ns()
    try:
        puntos = [a_punto(msg.topic, msg.payload, ahora_ns)]
    except Exception as e:      # ningún mensaje puede tumbar el servicio
        log.warning("Descartado %s: %s", msg.topic, e)
        return

    if not msg.retain:          # retenido = lectura antigua guardada en el broker
        try:
            puntos.append(aplicar_ia(client, userdata["tanques"], msg.topic, msg.payload, ahora_ns))
        except ValueError as e:
            log.warning("La IA no usa la lectura de %s: %s", msg.topic, e)
        except Exception:
            log.exception("Error inesperado de la IA con %s", msg.topic)

    for punto in puntos:
        try:
            userdata["influx"].write(record=punto)
        except Exception as e:
            log.error("Error escribiendo en InfluxDB: %s", e)


def main():
    influx = InfluxDBClient3(host=INFLUX_URL, database=INFLUX_DB, token=INFLUX_TOKEN, write_timeout=2000, write_no_sync=True, write_use_v2_api=False)
    escritor = Escritor(influx)
    tanques = {}                # (planta, tanque) -> IADeposito

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=os.environ.get("MQTT_CLIENT_ID", "puente-influx"), userdata={"influx": escritor, "tanques": tanques})
    client.username_pw_set(MQTT_USER, MQTT_PASS)
    client.on_connect = on_connect
    client.on_connect_fail = on_connect_fail
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    log.info("Broker %s:%s → InfluxDB %s, bd=%s, tabla=%s", MQTT_HOST, MQTT_PORT, INFLUX_URL, INFLUX_DB, TABLA)
    parar = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: parar.set())

    # MQTT va en otro hilo y reintenta solo, aunque el broker aún no haya arrancado
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
    client.loop_start()
    parar.wait()

    log.info("Parando: se guardan %d modelos", len(tanques))
    client.disconnect()
    client.loop_stop()          # espera al mensaje en curso: el modelo no queda a medias
    for clave, ia in tanques.items():
        guardar_modelo(clave, ia)
    escritor.cerrar()
    influx.close()


if __name__ == "__main__":
    main()