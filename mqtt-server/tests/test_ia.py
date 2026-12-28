"""
===============================================================================
Fichero:      test_ia.py
Descripción:  Tests del puente con IA. No necesitan MQTT ni InfluxDB.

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
Dependencias: pytest y las de docker/requirements.txt
Uso:          desde mqtt-server/:
                pip install -r docker/requirements.txt pytest
                python -m pytest
===============================================================================
"""
import importlib
import json
import math
import os
import sys
import threading
import time

import pytest

for v in ("INFLUX_TOKEN", "MQTT_USER", "MQTT_PASS"):
    os.environ.setdefault(v, "prueba")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ia_deposito import P_CALOR, P_FRIO, IADeposito  # noqa: E402

s = importlib.import_module("mqtt-server")      # el guion impide un import normal

BUENO = {"variedad": "Tempranillo", "temperatura": 20, "humedad": 60,
         "angulo_servo": 90, "consigna": 24}


class Falso:
    """Hace de cliente MQTT y de InfluxDB: apunta lo que recibe."""

    def __init__(self, falla=False):
        self.ordenes, self.puntos, self.falla = [], [], falla

    def publish(self, topic, payload, qos, retain):
        self.ordenes.append((topic, json.loads(payload), qos, retain))

    def write(self, record):
        if self.falla:
            raise OSError("InfluxDB caído")
        self.puntos.append(record.to_line_protocol())


class Mensaje:
    def __init__(self, payload, tanque="t1", retain=False):
        self.topic = f"bodega/p1/{tanque}/telemetria"
        self.payload = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.retain = retain


def lectura(ia, i, t=20, h=60, servo=90, variedad="Tempranillo"):
    return ia.procesar(t, h, servo, variedad, i * 10)


class Puente:
    """El puente con un InfluxDB falso."""

    def __init__(self, falla=False):
        self.influx, self.tanques = Falso(falla), {}

    def recibe(self, mqtt, msg):
        s.on_message(mqtt, {"influx": self.influx, "tanques": self.tanques}, msg)

    def filas(self, tabla):
        return [p for p in self.influx.puntos if p.startswith(tabla + ",")]


@pytest.fixture(autouse=True)
def configuracion(monkeypatch, tmp_path):
    monkeypatch.setattr(s, "CONTROL", True)
    monkeypatch.setattr(s, "MODELOS_DIR", str(tmp_path / "modelos"))


@pytest.fixture
def puente():
    return Puente()


# --- Ángulo y calidad (Tempranillo, 18-22 °C) --------------------------------
@pytest.mark.parametrize("t, angulo", [
    (30, 0), (24, 0), (23, 45), (22, 90), (20, 90), (18, 90), (17, 135), (16, 180), (5, 180)])
def test_angulo(t, angulo):
    assert lectura(IADeposito(), 0, t=t)["angulo_orden"] == angulo


def test_manda_la_mayor_desviacion():
    ia = IADeposito()
    lectura(ia, 0)
    assert ia._angulo(22.5, 23) == 45       # prevista peor que la medida
    assert ia._angulo(23, 21) == 45         # medida peor que la prevista


@pytest.mark.parametrize("t, calidad", [
    (15, 0), (16, 0), (17, 50), (18, 100), (22, 100), (23.5, 50), (25, 0), (30, 0)])
def test_calidad_en_los_bordes(t, calidad):
    assert lectura(IADeposito(), 0, t=t)["calidad"] == pytest.approx(calidad)


# --- Variedades ---------------------------------------------------------------
@pytest.mark.parametrize("variedad", ["Albariño", "ALBARIÑO", "albarino", " Albariño "])
def test_variedad_sin_mayusculas_ni_tildes(variedad):
    r = lectura(IADeposito(), 0, t=21, variedad=variedad)     # máximo de Albariño: 20
    assert r["angulo_orden"] == 45


def test_cambio_de_variedad_reinicia_la_calidad():
    ia = IADeposito()
    assert lectura(ia, 0, t=26)["calidad"] == 0
    r = lectura(ia, 1, t=17, variedad="Verdejo")
    assert r["calidad"] == 100 and r["angulo_orden"] == 90


def test_variedad_desconocida_no_publica(puente, caplog):
    mqtt = Falso()
    puente.recibe(mqtt, Mensaje({**BUENO, "variedad": "Syrah"}))
    assert mqtt.ordenes == []
    assert "variedad desconocida" in caplog.text
    assert len(puente.filas("fermentacion")) == 1
    assert "angulo_orden" not in puente.filas("ia")[0]


# --- Modelo, consumo y humedad ---------------------------------------------------
def test_solo_aprende_cuando_llega_el_valor_real():
    ia = IADeposito()
    for i in range(30):
        assert lectura(ia, i)["mae_modelo"] is None
    assert lectura(ia, 30)["mae_modelo"] is not None      # 5 minutos después


def test_consumo_con_la_hora_real():
    ia = IADeposito()
    ia.procesar(20, 60, 0, "Tempranillo", 0)
    ia.procesar(20, 60, 0, "Tempranillo", 36)       # 36 s = 0,01 h de frío a tope
    ia.procesar(20, 60, 135, "Tempranillo", 72)     # 0,01 h de calor a la mitad
    assert ia.kwh_frio == pytest.approx(P_FRIO * 0.01)
    assert ia.kwh_calor == pytest.approx(P_CALOR * 0.005)


def test_aviso_de_humedad():
    ia = IADeposito()
    avisos = [lectura(ia, i, h=50 if i < 800 else 60)["aviso_humedad"] for i in range(900)]
    primero = avisos.index(True)
    assert 829 <= primero <= 840        # al menos 5 min seguidos por encima


def test_corte_de_datos():
    ia = IADeposito()
    for i in range(100):
        lectura(ia, i, servo=0)
    kwh, comparadas = ia.kwh_frio, ia.comparadas
    ia.procesar(25, 60, 0, "Tempranillo", 990 + 61)     # la última llegó en t=990
    assert ia.kwh_frio == kwh and ia.comparadas == comparadas
    assert len(ia.temps) == len(ia.pendientes) == ia.humedad.en_ventana == 1


def test_un_pico_del_sensor_no_estropea_el_modelo():
    ia = IADeposito()
    for i in range(1000):
        r = lectura(ia, i, t=60 if i == 600 else 20 + math.sin(i / 50))
    assert r["prediccion_fiable"] and r["mae_modelo"] < 1


def test_60_segundos_justos_no_es_corte():
    ia = IADeposito()
    lectura(ia, 0)
    ia.procesar(20, 60, 90, "Tempranillo", 60)
    assert len(ia.temps) == 2


# --- Puente ----------------------------------------------------------------------
def test_mensaje_bueno_escribe_las_dos_tablas(puente):
    puente.recibe(Falso(), Mensaje(BUENO))
    cruda, ia = puente.influx.puntos
    assert cruda.startswith("fermentacion,planta=p1,tanque=t1,variedad=tempranillo "
                            "angulo_servo=90,consigna=24,humedad=60,temperatura=20 ")
    assert ia.startswith("ia,planta=p1,tanque=t1,variedad=tempranillo ")
    assert cruda.split()[-1] == ia.split()[-1]      # misma hora: se pueden cruzar


@pytest.mark.parametrize("payload", [
    b"", b"hola", b"\xff\xfe", b"5", b"[1, 2]", b"null", b"{}", b"[" * 100000,
    {**BUENO, "temperatura": None}, {**BUENO, "temperatura": 10**400},
])
def test_mensaje_invalido_se_descarta_entero(puente, payload):
    mqtt = Falso()
    puente.recibe(mqtt, Mensaje(payload))
    assert not mqtt.ordenes and not puente.influx.puntos and not puente.tanques
    puente.recibe(mqtt, Mensaje(BUENO))      # sigue vivo
    assert len(mqtt.ordenes) == 1


@pytest.mark.parametrize("cambio", [
    {"temperatura": 85}, {"temperatura": "20"}, {"temperatura": True},
    {"temperatura": float("nan")}, {"temperatura": float("inf")},
    {"humedad": -1}, {"humedad": 101}, {"angulo_servo": 181},
    {"variedad": None}, {"variedad": " "},
])
def test_la_ia_no_usa_valores_imposibles(puente, cambio):
    mqtt = Falso()
    puente.recibe(mqtt, Mensaje({**BUENO, **cambio}))
    assert not mqtt.ordenes and not puente.filas("ia") and not puente.tanques


def test_lectura_parcial_se_guarda_aunque_la_ia_no_la_use(puente):
    puente.recibe(Falso(), Mensaje({"temperatura": 20}))
    assert len(puente.filas("fermentacion")) == 1 and not puente.filas("ia")


def test_si_la_ia_falla_se_guarda_la_telemetria(puente, monkeypatch, caplog):
    def romper(*_):
        raise RuntimeError("fallo de prueba")
    monkeypatch.setattr(IADeposito, "procesar", romper)
    puente.recibe(Falso(), Mensaje(BUENO))
    assert len(puente.filas("fermentacion")) == 1
    assert "Error inesperado de la IA" in caplog.text


def test_dos_tanques_sin_mezclarse(puente):
    mqtt = Falso()
    for _ in range(3):
        puente.recibe(mqtt, Mensaje({**BUENO, "temperatura": 30}, "t1"))
    puente.recibe(mqtt, Mensaje({**BUENO, "temperatura": 17}, "t2"))
    assert mqtt.ordenes[2] == ("bodega/p1/t1/servo/orden", {"angulo": 0}, 1, False)
    assert mqtt.ordenes[3] == ("bodega/p1/t2/servo/orden", {"angulo": 135}, 1, False)
    t1, t2 = puente.tanques["p1", "t1"], puente.tanques["p1", "t2"]
    assert (t1.n, t2.n) == (3, 1)
    assert t1.calidad.get() == 0 and t2.calidad.get() == 0.5


def test_sin_control_calcula_pero_no_publica(puente, monkeypatch):
    monkeypatch.setattr(s, "CONTROL", False)
    mqtt = Falso()
    puente.recibe(mqtt, Mensaje({**BUENO, "temperatura": 30}))
    assert mqtt.ordenes == []
    assert "angulo_orden=0" in puente.filas("ia")[0]


def test_si_influx_falla_sigue_controlando(caplog):
    mqtt, puente = Falso(), Puente(falla=True)
    puente.recibe(mqtt, Mensaje(BUENO))
    puente.recibe(mqtt, Mensaje(BUENO))
    assert len(mqtt.ordenes) == 2 and "Error escribiendo" in caplog.text


def test_influx_lento_no_frena_las_ordenes():
    class Lento(Falso):
        def write(self, record):
            libre.wait(5)
            super().write(record)
    libre, mqtt, influx = threading.Event(), Falso(), Lento()
    escritor = s.Escritor(influx)
    inicio = time.monotonic()
    for _ in range(5):
        s.on_message(mqtt, {"influx": escritor, "tanques": {}}, Mensaje(BUENO))
    assert len(mqtt.ordenes) == 5 and time.monotonic() - inicio < 1
    libre.set()
    escritor.cerrar()
    assert len(influx.puntos) == 10         # no se pierde nada


def test_la_ia_ignora_lecturas_retenidas(puente):
    puente.recibe(Falso(), Mensaje(BUENO, retain=True))
    assert len(puente.filas("fermentacion")) == 1 and not puente.tanques


# --- Persistencia ----------------------------------------------------------------
def test_recuperacion_tras_reiniciar(puente):
    for _ in range(s.GUARDAR_CADA):
        puente.recibe(Falso(), Mensaje(BUENO))
    nuevo = Puente()
    nuevo.recibe(Falso(), Mensaje(BUENO))
    assert nuevo.tanques["p1", "t1"].n == s.GUARDAR_CADA + 1
    assert os.listdir(s.MODELOS_DIR) == ["p1+t1.pkl"]    # sin temporales


def test_modelo_recuperado_predice_igual(tmp_path):
    a = IADeposito()
    for i in range(500):
        lectura(a, i, t=20 + i / 500)
    a.guardar(tmp_path / "a.pkl")
    b = IADeposito.cargar(tmp_path / "a.pkl")
    assert lectura(a, 500, t=21) == lectura(b, 500, t=21)


def test_modelo_de_otra_version_empieza_de_cero(tmp_path):
    a = IADeposito()
    lectura(a, 0)
    del a.comparadas
    a.guardar(tmp_path / "a.pkl")
    assert IADeposito.cargar(tmp_path / "a.pkl").n == 0


@pytest.mark.parametrize("contenido", [b"", b"basura", b"\x80\x05N."])
def test_fichero_danado_empieza_de_cero(tmp_path, caplog, contenido):
    (tmp_path / "malo.pkl").write_bytes(contenido)
    assert IADeposito.cargar(tmp_path / "malo.pkl").n == 0
    assert "se empieza de cero" in caplog.text