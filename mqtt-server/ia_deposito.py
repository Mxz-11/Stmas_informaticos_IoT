"""
===============================================================================
Fichero:      ia_deposito.py
Descripción:  IA en línea con River para un depósito en fermentación maloláctica:
              anticipa la temperatura, calcula el ángulo del servo, puntúa la
              calidad, avisa si sube la humedad y estima el consumo eléctrico.
              Aquí solo hay cálculo (ni MQTT ni InfluxDB).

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
Dependencias: river
Uso:          módulo importado por mqtt-server.py; un objeto por planta/tanque:
                ia = IADeposito.cargar("planta1+tanque3.pkl")
                r = ia.procesar(temperatura, humedad, angulo_servo,
                                "Tempranillo", time.time())
===============================================================================
"""
import logging
import os
import pickle
import unicodedata
from collections import deque

from river import linear_model, metrics, preprocessing, stats, utils

log = logging.getLogger("ia")

INTERVALO_S = float(os.environ.get("INTERVALO_S", "10"))  # segundos entre lecturas de la ESP32
CORTE_S = 60            # más tiempo sin datos se trata como un corte
SALTO_C = 2.0           # un cambio mayor entre dos lecturas es un pico del sensor
if not 0 < INTERVALO_S < CORTE_S:
    raise SystemExit(f"INTERVALO_S debe estar entre 0 y {CORTE_S} segundos")

# Límites de temperatura por variedad (mín, máx) en °C, sin mayúsculas ni tildes
LIMITES = {
    "tempranillo": (18, 22),
    "garnacha": (18, 20),
    "monastrell": (18, 20),
    "verdejo": (16, 18),
    "albarino": (16, 20),
    "moscatel": (16, 18),
}

# Calidad: márgenes a partir de los que la conveniencia es 0
MARGEN_FRIO = 2.0       # 18 - 16 grados (AWRI, 2012)
MARGEN_CALOR = 3.0      # 25 - 22 grados (AWRI, 2020)

# Consumo: todo son SUPUESTOS, cambiar por datos reales
VOLUMEN_L = float(os.environ.get("VOLUMEN_L", "5000"))
EER_FRIO = float(os.environ.get("EER_FRIO", "3"))         # rendimiento de la enfriadora
COP_CALOR = float(os.environ.get("COP_CALOR", "1"))       # 1 = resistencia eléctrica
PRECIO_KWH = float(os.environ.get("PRECIO_KWH", "0.15"))  # euros/kWh
C_AGUA = 4.18           # kJ/(kg K); el vino se aproxima como agua, 1 kg/L
RITMO = 1.0             # grados por hora con la válvula abierta del todo

ENERGIA_GRADO = VOLUMEN_L * C_AGUA / 3600             # kWh térmicos por grado
P_FRIO = ENERGIA_GRADO * RITMO / EER_FRIO             # kW eléctricos
P_CALOR = ENERGIA_GRADO * RITMO / COP_CALOR
X_FRIO = ENERGIA_GRADO / EER_FRIO * PRECIO_KWH        # euros por enfriar 1 grado
Y_CALOR = ENERGIA_GRADO / COP_CALOR * PRECIO_KWH      # euros por calentar 1 grado


def normalizar(texto):
    """'Albariño' -> 'albarino': sin mayúsculas, tildes ni espacios sobrantes."""
    letras = unicodedata.normalize("NFD", texto.strip().lower())
    return "".join(c for c in letras if not unicodedata.combining(c))


class AvisoHumedad:
    """Avisa si la humedad sube de forma sostenida (rango intercuartil)."""

    def __init__(self, factor=1.5, minimo=1.0, corta=30, larga=360, sostenido=30):
        self.factor, self.minimo = factor, minimo
        self.corta, self.larga, self.sostenido = corta, larga, sostenido
        self.q1, self.q3 = stats.Quantile(0.25), stats.Quantile(0.75)
        self.n = 0                              # lecturas en total
        self.vaciar()

    def vaciar(self):
        """Tras un corte se vacían las ventanas; los cuartiles aprendidos se conservan."""
        self.media_corta = utils.Rolling(stats.Mean, window_size=self.corta)
        self.media_larga = utils.Rolling(stats.Mean, window_size=self.larga)
        self.en_ventana = self.seguidas = 0

    def procesar(self, humedad):
        self.media_corta.update(humedad)
        self.media_larga.update(humedad)
        self.n += 1
        self.en_ventana += 1
        if self.en_ventana < self.larga:
            return False
        subida = self.media_corta.get() - self.media_larga.get()
        if self.n >= 2 * self.larga:
            q1, q3 = self.q1.get(), self.q3.get()
            limite = max(q3 + self.factor * (q3 - q1), self.minimo)
            if subida > limite:
                self.seguidas += 1          # no se aprende de lo anómalo
                return self.seguidas >= self.sostenido
        self.seguidas = 0
        self.q1.update(subida)
        self.q3.update(subida)
        return False


class IADeposito:
    def __init__(self, modelo=None, intervalo=INTERVALO_S):
        # Las ventanas se cuentan en lecturas: dependen del intervalo de envío
        self.intervalo = intervalo
        self.minuto = max(1, round(60 / intervalo))
        self.horizonte = round(300 / intervalo)     # 5 minutos
        self.hora = round(3600 / intervalo)

        self.modelo = modelo or (preprocessing.StandardScaler() | linear_model.LinearRegression())
        self.temps = deque(maxlen=self.horizonte + 1)
        self.pendientes = deque()       # (x, temperatura, cambio) a la espera del valor real
        self.mae_modelo = utils.Rolling(metrics.MAE, window_size=self.hora)
        self.mae_base = utils.Rolling(metrics.MAE, window_size=self.hora)
        self.comparadas = 0             # predicciones ya comprobadas
        self.humedad = AvisoHumedad(corta=self.horizonte, larga=self.hora, sostenido=self.horizonte)
        self.kwh_frio = self.kwh_calor = 0.0
        self.variedad = None
        self.calidad = stats.Mean()
        self.n = 0
        self.ultima = None              # hora de llegada de la última lectura

    # 1. Anticipación de la temperatura ---------------------------------
    def _predecir(self, t, servo):
        self.temps.append(t)
        # Aprende con la predicción hecha hace 5 min, ahora que se conoce el valor real
        if len(self.pendientes) == self.horizonte:
            x, t_antes, cambio_pred = self.pendientes.popleft()
            self.mae_modelo.update(t, t_antes + cambio_pred)
            self.mae_base.update(t, t_antes)    # referencia: "no cambia nada"
            self.modelo.learn_one(x, t - t_antes)
            self.comparadas += 1
        x = {
            "temperatura": t,
            "cambio_1min": t - self.temps[max(0, len(self.temps) - 1 - self.minuto)],
            "cambio_5min": t - self.temps[0],
            "servo": servo,
        }
        cambio = float(self.modelo.predict_one(x))
        self.pendientes.append((x, t, cambio))
        fiable = (self.n > self.hora and len(self.temps) == self.temps.maxlen and self.mae_modelo.get() < self.mae_base.get())
        return t + cambio, fiable

    # 2. Ángulo del servo ------------------------------------------------
    def _angulo(self, *temperaturas, margen=2.0):
        """90 = reposo, 0 = frío máximo, 180 = calor máximo."""
        exceso = max(max(temperaturas) - self.t_max, 0)
        defecto = max(self.t_min - min(temperaturas), 0)
        if exceso >= defecto:
            return round(90 - 90 * min(1, exceso / margen))
        return round(90 + 90 * min(1, defecto / margen))

    # 3. Calidad ----------------------------------------------------------
    def _conveniencia(self, t):
        """Función de conveniencia de Derringer y Suich, adaptada a un rango.

        Derringer, G. y Suich, R. (1980). Simultaneous Optimization of Several
        Response Variables. Journal of Quality Technology, 12(4), 214-219.
        """
        if t < self.t_min:
            return max(0.0, 1 - (self.t_min - t) / MARGEN_FRIO)
        if t > self.t_max:
            return max(0.0, 1 - (t - self.t_max) / MARGEN_CALOR)
        return 1.0

    # 4. Consumo ------------------------------------------------------------
    def _consumo(self, servo, segundos):
        """Suma el intervalo que acaba ahora, según la apertura del servo."""
        horas = segundos / 3600
        if servo < 0:
            self.kwh_frio += P_FRIO * -servo * horas
        else:
            self.kwh_calor += P_CALOR * servo * horas

    def _fijar_variedad(self, variedad):
        clave = normalizar(variedad)
        if clave != self.variedad:
            self.variedad = clave
            self.calidad = stats.Mean()     # otro vino: el índice empieza de nuevo
        self.t_min, self.t_max = LIMITES.get(clave, (None, None))
        return clave in LIMITES

    def procesar(self, t, h, angulo_servo, variedad, ahora):
        """Procesa una lectura. `ahora` es la hora de llegada en segundos.

        Los valores que aún no existen se devuelven como None.
        """
        conocida = self._fijar_variedad(variedad)
        self.n += 1
        servo = (angulo_servo - 90) / 90    # -1 enfría, 0 reposo, +1 calienta

        if self.ultima is not None:
            segundos = ahora - self.ultima
            if 0 <= segundos <= CORTE_S:
                self._consumo(servo, segundos)
            else:       # corte de datos (o reloj cambiado): no se aprende de ese salto
                self.temps.clear()
                self.pendientes.clear()
                self.humedad.vaciar()
        self.ultima = ahora

        if self.temps and abs(t - self.temps[-1]) > SALTO_C:
            self.temps.clear()      # un solo pico aprendido estropea el modelo durante horas
            self.pendientes.clear()

        t_pred, fiable = self._predecir(t, servo)
        aviso = self.humedad.procesar(h)
        angulo = calidad = None
        if conocida:
            angulo = self._angulo(t, t_pred) if fiable else self._angulo(t)
            self.calidad.update(self._conveniencia(t))
            calidad = 100 * self.calidad.get()

        return {
            "temperatura_pred": t_pred,
            "prediccion_fiable": fiable,
            "mae_modelo": self.mae_modelo.get() if self.comparadas else None,
            "mae_base": self.mae_base.get() if self.comparadas else None,
            "angulo_orden": angulo,
            "calidad": calidad,
            "aviso_humedad": aviso,
            "coste_frio": self.kwh_frio * PRECIO_KWH,
            "coste_calor": self.kwh_calor * PRECIO_KWH,
        }

    # Persistencia ---------------------------------------------------------
    def guardar(self, fichero):
        """Escritura atómica: nunca queda un fichero a medias."""
        with open(f"{fichero}.tmp", "wb") as f:
            pickle.dump(self, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f"{fichero}.tmp", fichero)

    @classmethod
    def cargar(cls, fichero, intervalo=INTERVALO_S):
        """Recupera el modelo guardado o empieza de cero si no existe o no sirve."""
        if os.path.exists(fichero):
            try:
                # pickle ejecuta código al cargar: usar solo ficheros propios
                with open(fichero, "rb") as f:
                    ia = pickle.load(f)
                nueva = cls(intervalo=intervalo)
                if (isinstance(ia, cls) and ia.intervalo == intervalo and vars(nueva).keys() <= vars(ia).keys()):
                    return ia
                log.warning("%s es de otro tipo, intervalo o versión; se empieza de cero", fichero)
            except Exception as e:      # un pickle dañado puede lanzar casi cualquier error
                log.warning("%s está dañado (%s); se empieza de cero", fichero, e)
        return cls(intervalo=intervalo)