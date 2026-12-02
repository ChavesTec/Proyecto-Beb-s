# ============================================================
# cuna.py · EP03 Lógica de la cuna (sin hardware ni red)
#
# Reglas (README_BASE_DATOS.md y migraciones):
#   * Los umbrales, la repetición de alertas y la luz están en configuracion;
#     la app los cambia y la cuna usa los últimos que leyó.
#   * El buzzer avisa al salir del rango y repite cada alerta_repeticion_min
#     (CA-09.2), igual que las alertas de la base.
#   * El movimiento solo cuenta dentro de las ventanas de horarios (CA-10.2).
#     La base descarta lo demás; aquí se calcula igual para que el buzzer
#     tampoco suene fuera de ellas.
#   * La base crea las alertas al recibir los eventos: la cuna NO inserta en
#     alertas (saldrían dos mensajes).
#   * Lo que no llega a la base espera en una cola y se reenvía con su
#     ocurrido_en original (RNF-17).
#
# Se prueba en la PC (tests/test_firmware_cuna.py).
# ============================================================

import time

from sonidos import Plazo, _nuevo_candado

SEGUNDOS_UTC_A_LOCAL = -6 * 3600      # Costa Rica, sin horario de verano
MINUTOS_SEMANA = 7 * 1440
FALLAS_DHT = 3                        # lecturas fallidas seguidas antes de avisar


# El reloj solo se usa después de que NTP lo puso en UTC. Thonny pone la hora
# LOCAL de la PC al conectarse: con eso el año parece válido, pero la cuna
# restaría 6 h de más y vería todo fuera de las ventanas.
RELOJ = {"ntp": False}


def reloj_en_hora():
    return RELOJ["ntp"] and time.gmtime()[0] >= 2024


def momento_local():
    """(día, minuto del día) en Costa Rica, con 0 = domingo. None si el reloj no está en hora."""
    if not reloj_en_hora():
        return None
    t = time.gmtime(time.time() + SEGUNDOS_UTC_A_LOCAL)
    return (t[6] + 1) % 7, t[3] * 60 + t[4]       # en MicroPython 0 = lunes


def _minutos(hora):
    """'21:30:00' -> 1290"""
    return int(hora[0:2]) * 60 + int(hora[3:5])


def en_ventana(horarios, dia, minuto):
    """Igual que esta_en_horario() en la base: el fin no se incluye y una
    ventana puede cruzar la medianoche y el fin de semana."""
    ahora = dia * 1440 + minuto
    for h in horarios:
        inicio = _minutos(h["hora_inicio"])
        duracion = (_minutos(h["hora_fin"]) - inicio) % 1440
        for d in h["dias"]:
            if (ahora - d * 1440 - inicio) % MINUTOS_SEMANA < duracion:
                return True
    return False


class Cuna:
    def __init__(self, umbral_cm=3.0):
        self.umbral_cm = umbral_cm
        # Mismos valores iniciales que la tabla configuracion (CA-09.4).
        self.rangos = {"temperatura": (18.0, 26.0), "humedad": (40.0, 60.0)}
        self.repeticion_min = 10
        self.luz = 0
        self.horarios = None          # None = todavía no se han leído
        self.temperatura = None
        self.humedad = None
        self.fallas_dht = 0
        self.distancia = None
        self._referencia = None       # última distancia válida
        self.movimiento = Plazo()     # hubo movimiento hace poco (vista en vivo)
        self._avisado = {"temperatura_baja": Plazo(), "temperatura_alta": Plazo(),
                         "humedad_baja": Plazo(), "humedad_alta": Plazo()}

    # ------------------------------------------------------------ la base
    def aplicar_config(self, fila):
        """Toma la fila de configuracion. Un rango inválido se ignora."""
        nuevos = {}
        for nombre, minimo, maximo in (("temperatura", "temp_min", "temp_max"),
                                       ("humedad", "hum_min", "hum_max")):
            try:
                rango = float(fila[minimo]), float(fila[maximo])
            except (KeyError, TypeError, ValueError):
                rango = self.rangos[nombre]
            nuevos[nombre] = rango if rango[0] < rango[1] else self.rangos[nombre]
        self.rangos = nuevos          # se reemplaza entero: el otro núcleo nunca ve medio cambio
        try:
            self.repeticion_min = max(1, min(1440, int(fila["alerta_repeticion_min"])))
            self.luz = max(0, min(100, int(fila["luz_intensidad"])))
        except (KeyError, TypeError, ValueError):
            pass

    def vigilando(self, momento):
        """¿Cuenta el movimiento ahora? None si falta la hora: entonces decide la base."""
        if self.horarios is None:
            return False
        if momento is None:
            return None
        return en_ventana(self.horarios, momento[0], momento[1])

    # ------------------------------------------------------------ sensores
    def al_medir_distancia(self, distancia):
        """Devuelve cuántos cm cambió si es movimiento; si no, None. Sin eco
        (None) se conserva la referencia anterior."""
        self.distancia = distancia
        if distancia is None:
            return None
        anterior, self._referencia = self._referencia, distancia
        if anterior is None:
            return None               # la primera lectura solo es la referencia
        cambio = abs(distancia - anterior)
        return cambio if cambio >= self.umbral_cm else None

    def al_medir_ambiente(self, lectura, ahora):
        """lectura = (temperatura, humedad) o None si falló el sensor.
        Devuelve los avisos nuevos, p. ej. ['humedad_alta']."""
        if lectura is None:
            self.fallas_dht += 1
            if self.fallas_dht >= FALLAS_DHT:     # una falla suelta del DHT22 es normal
                self.temperatura = self.humedad = None
            fuera = ()
        else:
            self.fallas_dht = 0
            self.temperatura = round(float(lectura[0]), 1)
            self.humedad = round(float(lectura[1]), 1)
            fuera = self._fuera_de_rango()

        avisos = []
        for tipo, plazo in self._avisado.items():
            repetido = plazo.activo(ahora)        # se consulta siempre para que venza (ver Plazo)
            if tipo in fuera and not repetido:
                plazo.empezar(ahora, self.repeticion_min * 60000)
                avisos.append(tipo)
        return avisos

    def _fuera_de_rango(self):
        fuera = []
        rangos = self.rangos
        for nombre, valor in (("temperatura", self.temperatura), ("humedad", self.humedad)):
            minimo, maximo = rangos[nombre]
            if valor < minimo:
                fuera.append(nombre + "_baja")
            elif valor > maximo:
                fuera.append(nombre + "_alta")
        return fuera

    # --------------------------------------------------- hacia la base
    def muestras(self):
        """Eventos para el historial (uno por minuto). Vacío si el DHT22 no responde."""
        temperatura, humedad = self.temperatura, self.humedad
        if temperatura is None or humedad is None:
            return []
        return [{"tipo": "temperatura", "valor": temperatura, "unidad": "°C"},
                {"tipo": "humedad", "valor": humedad, "unidad": "%"}]

    def lectura(self, ahora, sonando=None):
        """p_lectura de registrar_senal (vista en vivo de la app)."""
        distancia = self.distancia
        datos = {"temperatura": self.temperatura, "humedad": self.humedad,
                 "luz_intensidad": self.luz, "movimiento": self.movimiento.activo(ahora),
                 "distancia_cm": None if distancia is None else round(distancia, 1)}
        if sonando:
            datos["reproduciendo"] = sonando
        if self.fallas_dht >= FALLAS_DHT:
            datos["aviso"] = "El sensor de temperatura y humedad no responde"
        return datos


class Cola:
    """Eventos que todavía no llegan a la base (en RAM). Los dos núcleos agregan
    y solo el núcleo 0 envía. Si se llena, se pierden los más viejos."""

    def __init__(self, maximo=60):
        self.maximo = maximo
        self.elementos = []
        self._candado = _nuevo_candado()

    def __len__(self):
        return len(self.elementos)

    def agregar(self, evento):
        with self._candado:
            self.elementos.append(evento)
            while len(self.elementos) > self.maximo:
                self.elementos.pop(0)

    def enviar(self, insertar, maximo=5):
        """Envía en orden hasta `maximo`, para que un atraso largo no retrase la
        señal de vida ni los comandos. Si insertar falla, conserva lo que falta."""
        for _ in range(maximo):
            with self._candado:
                if not self.elementos:
                    return
                evento = self.elementos[0]
            insertar(evento)          # la red va fuera del candado: no frena al núcleo 1
            with self._candado:
                # Si la cola se llenó mientras tanto, este evento ya salió por viejo.
                if self.elementos and self.elementos[0] is evento:
                    self.elementos.pop(0)
