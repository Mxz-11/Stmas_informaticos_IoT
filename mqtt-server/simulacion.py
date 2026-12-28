"""
===============================================================================
Fichero:      simulacion.py
Descripción:  Prueba de la IA con datos SIMULADOS: compara modelos y mide el
              error, el aviso de fuga y la recuperación tras reiniciar.
              No sustituye a las pruebas con el prototipo.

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
Uso:          python simulacion.py
===============================================================================
"""
import math
import os
import random
import tempfile

from river import linear_model, preprocessing, tree

import ia_deposito as I

PASO_S = 10     # segundos por lectura simulada


def simular(modelo=None, horas=24, fuga=None, semilla=1, prediccion=True, constante=1800):
    """`constante` (s): lentitud del depósito. Con el servo a tope cambia 8/constante °C/s:
    1800 -> 16 °C/h (depósito pequeño); 28800 -> 1 °C/h (el supuesto del consumo).
    """
    rnd = random.Random(semilla)
    ia = I.IADeposito(modelo, intervalo=PASO_S)
    if not prediccion:      # se predice igual, pero nunca se usa para controlar
        predecir = ia._predecir
        ia._predecir = lambda t, servo: (predecir(t, servo)[0], False)
    T, H, angulo = 20.0, 35.0, 90
    fuera, aviso, falsos, mm, mb = 0, None, 0, [], []
    N = horas * 360
    for i in range(N):
        amb = 20 + 6 * math.sin(2 * math.pi * i / (4 * 360))      # ciclo de 4 h
        u = (angulo - 90) / 90
        T += (PASO_S / constante) * (amb - T + 8 * u)
        H += 0.002 * (35 - H) + rnd.gauss(0, 0.03)
        h = H + (0 if fuga is None or i < fuga else 0.01 * (i - fuga)) + rnd.gauss(0, 0.1)
        # El servo simulado obedece al momento: angulo_servo = última orden
        r = ia.procesar(T + rnd.gauss(0, 0.03), h, angulo, "Tempranillo", i * PASO_S)
        angulo = r["angulo_orden"]
        fuera += not 18 <= T <= 22
        if r["aviso_humedad"]:
            if fuga is not None and i >= fuga:
                aviso = aviso or i
            else:
                falsos += 1
        if i > 720:
            mm.append(r["mae_modelo"])
            mb.append(r["mae_base"])
    return dict(mae=round(float(sum(mm) / len(mm)), 3), base=round(sum(mb) / len(mb), 3),
                fuera_pct=round(100 * fuera / N, 1), falsos=falsos,
                retraso_min=None if aviso is None else round((aviso - fuga) / 6, 1),
                calidad=round(r["calidad"], 1),
                coste_frio=round(r["coste_frio"], 2), coste_calor=round(r["coste_calor"], 2))


if __name__ == "__main__":
    S = preprocessing.StandardScaler
    for s in (1, 2, 3):
        print("semilla", s)
        print("  LinearRegression  ", simular(semilla=s))
        print("  PARegressor       ", simular(S() | linear_model.PARegressor(C=0.01, mode=2, eps=0.01), semilla=s))
        print("  HoeffdingAdaptive ", simular(tree.HoeffdingAdaptiveTreeRegressor(seed=1), semilla=s))
        print("  Sin predicción    ", simular(semilla=s, prediccion=False))
        print("  Con fuga a las 12h", simular(fuga=12 * 360, semilla=s))
        print("  Depósito lento    ", simular(semilla=s, constante=28800))
    print("X (enfriar 1 grado) = %.2f kWh, %.2f EUR" % (I.ENERGIA_GRADO / I.EER_FRIO, I.X_FRIO))
    print("Y (calentar 1 grado) = %.2f kWh, %.2f EUR" % (I.ENERGIA_GRADO / I.COP_CALOR, I.Y_CALOR))

    # Persistencia
    with tempfile.TemporaryDirectory() as carpeta:
        fichero = os.path.join(carpeta, "prueba.pkl")
        a = I.IADeposito()
        for i in range(100):
            a.procesar(20, 35, 90, "Tempranillo", i * PASO_S)
        a.guardar(fichero)
        b = I.IADeposito.cargar(fichero)
        r = b.procesar(24, 35, 90, "Tempranillo", 1000)
        print("Recuperado con", b.n - 1, "lecturas; siguiente:", r["angulo_orden"])
