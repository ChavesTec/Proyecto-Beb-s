# ============================================================
# main.py · EP03 Cuna inteligente conectada a Supabase (MicroPython)
#
# Placa: Raspberry Pi Pico W con HC-SR04, DHT22, cuatro LEDs y un buzzer
# pasivo (conexiones en perifericos.py; los pines se cambian en config.json).
# Copiar a la placa: main.py, cuna.py, sonidos.py, perifericos.py,
# ../comun/supabase_micro.py y config.json (a partir de config.example.json;
# NO se sube a Git).
#
# Contrato con la base (README_BASE_DATOS.md, "Contrato para los dispositivos"):
#   * Inicia sesión con la cuenta del controlador y busca su id por código.
#   * Lee configuracion (umbrales, repetición y luz) cada pocos segundos y las
#     ventanas de movimiento (horarios) cada 30 s.
#   * registrar_senal cada 5 s con la lectura en vivo.
#   * Inserta temperatura y humedad en eventos cada minuto y al salir del
#     rango, y movimiento cuando ocurre dentro de una ventana. Las alertas las
#     crean los triggers.
#   * Comandos: audio_reproducir {"patron": n} o {"modo": "hablar"} (tono
#     continuo hasta audio_detener), audio_detener, probar_luz y
#     probar_buzzer. Cualquier otro se marca fallido.
#
# Núcleos (Pico W):
#   * Núcleo 0 (bucle principal): Wi-Fi y Supabase. El chip CYW43 y la pila
#     lwIP se atienden desde aquí; con la red en el núcleo 1 la placa se
#     desconectaba al rato.
#   * Núcleo 1 (_thread): sensores, LEDs y buzzer. Nunca usa la red, así que
#     una petición HTTPS lenta no corta el sonido ni las lecturas.
# ============================================================

import json
import time

import network

try:
    import gc
except ImportError:
    gc = None

from cuna import RELOJ, Cola, Cuna, momento_local, reloj_en_hora
from sonidos import NOMBRE_HABLAR, PATRONES, Plazo, Reproductor, ticks_add, ticks_diff, ticks_ms
from supabase_micro import ClienteSupabase, ErrorSupabase

# Núcleo 0 (red)
MS_RED = 2000              # configuracion y comandos
MS_SENAL = 5000            # contrato: señal de vida cada 5 s
MS_HORARIOS = 30000        # ventanas de movimiento
MS_MUESTRA = 60000         # contrato: muestra para el historial cada minuto
MS_HORA = 60000            # reintento de NTP si el reloj no está en hora
COLUMNAS_CONFIG = "temp_min,temp_max,hum_min,hum_max,alerta_repeticion_min,luz_intensidad"
FALLAS_PARA_RECONECTAR = 10
PM_SIN_AHORRO = 0xa11140   # CYW43: sin ahorro de energía, la conexión no se duerme

# Núcleo 1 (sensores, LEDs y buzzer)
MS_MOVIMIENTO = 1000
MS_AMBIENTE = 2000         # mínimo que admite el DHT22
MS_ALERTA = 3000           # cuánto suena el buzzer en cada alerta
MS_MOVIMIENTO_RECIENTE = 10000    # «Movimiento: Sí» en la app
MS_ENTRE_EVENTOS_MOVIMIENTO = 10000   # no llenar el historial: la base avisa 1 vez por minuto
MS_PRUEBA_LUZ = 2000
MS_PRUEBA_BUZZER = 1200    # una vuelta del patrón de alerta
PILA_NUCLEO_1 = 8192


def cargar_config():
    with open("config.json") as f:
        cfg = json.load(f)
    # Con los valores de ejemplo, getaddrinfo falla y cada vuelta da «OSError -2».
    for clave in ("supabase_url", "supabase_anon_key", "wifi_ssid"):
        valor = cfg.get(clave) or ""
        if not valor or "<" in valor:
            raise ValueError("config.json: falta el valor real de %s" % clave)
    return cfg


def liberar_memoria():
    if gc:
        gc.collect()


def sincronizar_hora():
    try:
        import ntptime

        ntptime.settime()   # UTC
        RELOJ["ntp"] = True
        print("hora: sincronizada por NTP")
        return True
    except Exception as e:
        print("hora: NTP falló", e)
        return False


def ahora_iso():
    if not reloj_en_hora():  # sin NTP (o con la hora local de Thonny): mejor que la base ponga la hora
        return None
    return "%04d-%02d-%02dT%02d:%02d:%02dZ" % time.gmtime()[:6]


DIAS = ("dom", "lun", "mar", "mié", "jue", "vie", "sáb")


def texto_momento(momento):
    """Para la consola: la hora con la que se decidió, p. ej. «mié 13:35 hora de CR»."""
    if momento is None:
        return "sin hora: decide la base"
    return "%s %02d:%02d hora de CR" % (DIAS[momento[0]], momento[1] // 60, momento[1] % 60)


class Wifi:
    """Reconexión sin bloquear: pide conectar y sigue; revisa en la próxima vuelta."""

    def __init__(self, cfg, reintento_s=30):
        self.cfg = cfg
        self.reintento_ms = reintento_s * 1000
        self.wlan = network.WLAN(network.STA_IF)
        self.espera = Plazo()

    def conectado(self):
        ahora = ticks_ms()
        esperando = self.espera.activo(ahora)
        if self.wlan.isconnected():
            return True
        if not esperando:
            self.espera.empezar(ahora, self.reintento_ms)
            print("wifi: conectando")
            try:
                self.wlan.active(True)
                try:
                    self.wlan.config(pm=PM_SIN_AHORRO)   # solo existe en la Pico W
                except Exception:
                    pass
                self.wlan.connect(self.cfg["wifi_ssid"], self.cfg["wifi_clave"])
            except OSError as e:
                print("wifi:", e)
        return False

    def reiniciar(self):
        """La placa cree estar conectada pero no llega nada: se fuerza una conexión nueva."""
        print("wifi: sin respuesta de la base, se reinicia la conexión")
        try:
            self.wlan.disconnect()
        except OSError:
            pass
        self.espera.cancelar()


class Agente:
    """Red (núcleo 0): configuración, comandos, señal y eventos."""

    def __init__(self, cfg, cuna, reproductor, cliente=None):
        self.cfg = cfg
        self.cuna = cuna
        self.reproductor = reproductor
        self.cliente = cliente or ClienteSupabase(cfg["supabase_url"], cfg["supabase_anon_key"],
                                                  cfg["correo_controlador"], cfg["clave_controlador"])
        self.ms_sonido = int(cfg.get("segundos_sonido", 60) * 1000)
        # Tope de «Hablar» por si la app se cierra con el botón encendido.
        self.ms_hablar = int(cfg.get("segundos_hablar_max", 300) * 1000)
        self.dispositivo_id = None
        self.cola = Cola()
        self.destello = Plazo()         # probar_luz
        self.pedir_muestra = False      # el núcleo 1 avisa que algo salió del rango
        self.en_linea = False           # la última vuelta de red salió bien
        self.activo = True
        self.fallas = 0
        self.espera_senal = Plazo()
        self.espera_horarios = Plazo()
        self.espera_muestra = Plazo()
        self.espera_hora = Plazo()

    # ----------------------------------------------- eventos (sin usar la red)
    def encolar(self, evento):
        """Lo usan los dos núcleos."""
        hora = ahora_iso()
        if hora:
            evento["ocurrido_en"] = hora
        elif not self.en_linea:
            return          # sin hora ni red, llegaría después con una hora falsa
        self.cola.agregar(evento)

    def muestrear(self, ahora):
        """Cada minuto o al salir del rango, aunque no haya red (RNF-17)."""
        esperando = self.espera_muestra.activo(ahora)
        if esperando and not self.pedir_muestra:
            return
        if ahora_iso() is None and not self.en_linea:
            return          # encolar() la descartaría: se espera a tener hora o red
        self.pedir_muestra = False
        muestras = self.cuna.muestras()
        if not muestras:
            return          # el DHT22 aún no responde: se intenta en la próxima vuelta
        for evento in muestras:
            self.encolar(evento)
        self.espera_muestra.cancelar()
        self.espera_muestra.empezar(ahora, MS_MUESTRA)

    # ---------------------------------------------------------------- base
    def preparar(self):
        self.cliente.iniciar_sesion()
        self.dispositivo_id = self.cliente.id_dispositivo(self.cfg["codigo_dispositivo"])
        print("Conectada a la base como", self.cfg["codigo_dispositivo"])

    def aplicar_config(self):
        fila = self.cliente.leer_config(self.dispositivo_id, COLUMNAS_CONFIG)
        if fila:
            self.cuna.aplicar_config(fila)

    def ejecutar_comando(self, c):
        """Devuelve (estado, resultado)."""
        tipo, ahora = c["tipo"], ticks_ms()
        if tipo == "audio_reproducir":
            parametros = c.get("parametros")
            if not isinstance(parametros, dict):
                parametros = {}
            if parametros.get("modo") == "hablar":
                self.reproductor.hablar(ahora, self.ms_hablar)
                return "ejecutado", NOMBRE_HABLAR
            numero = parametros.get("patron")
            if not self.reproductor.reproducir(numero, ahora, self.ms_sonido):
                return "fallido", "La cuna no tiene ese patrón de sonido"
            return "ejecutado", PATRONES[numero][0]
        if tipo == "audio_detener":
            self.reproductor.detener()
        elif tipo == "probar_luz":
            self.destello.empezar(ahora, MS_PRUEBA_LUZ)
        elif tipo == "probar_buzzer":
            self.reproductor.alertar(ahora, MS_PRUEBA_BUZZER)
        else:
            return "fallido", "La cuna no admite la orden %s" % tipo
        return "ejecutado", None

    def atender_comandos(self):
        for c in self.cliente.comandos_pendientes(self.dispositivo_id):
            estado, resultado = self.ejecutar_comando(c)
            self.cliente.marcar_comando(c["id"], estado, resultado, ahora_iso())

    def insertar(self, evento):
        datos = {"dispositivo_id": self.dispositivo_id}
        datos.update(evento)
        try:
            self.cliente.insertar_evento(datos)
        except ErrorSupabase as e:
            # Si la base rechaza el evento, reintentarlo trabaría toda la cola.
            if e.estado in (401, 408, 429) or not 400 <= e.estado < 500:
                raise
            print("Evento descartado:", evento["tipo"], e)

    def vuelta(self, ahora):
        """Una vuelta del ciclo de red."""
        liberar_memoria()               # cada HTTPS deja basura; sin esto se fragmenta la RAM
        esperando_hora = self.espera_hora.activo(ahora)
        if ahora_iso() is None and not esperando_hora:
            sincronizar_hora()
            self.espera_hora.empezar(ahora, MS_HORA)
        if self.dispositivo_id is None:
            self.preparar()
        self.aplicar_config()           # CA-11.3: también al arrancar
        self.atender_comandos()
        if not self.espera_senal.activo(ahora):
            actual = ticks_ms()
            self.cliente.registrar_senal(self.dispositivo_id,
                                         self.cuna.lectura(actual, self.reproductor.sonando(actual)))
            # Un poco menos de 5 s: las vueltas son cada 2 s y así no se salta a 6 s.
            self.espera_senal.empezar(ahora, MS_SENAL - MS_RED // 2)
        if not self.espera_horarios.activo(ahora):
            self.cuna.horarios = self.cliente.leer_horarios(self.dispositivo_id, "movimiento")
            self.espera_horarios.empezar(ahora, MS_HORARIOS)
        self.cola.enviar(self.insertar)

    def sin_red(self):
        self.en_linea = False
        for espera in (self.espera_senal, self.espera_horarios, self.espera_hora):
            espera.cancelar()           # al volver la red se hace todo enseguida

    def vuelta_segura(self, ahora):
        """vuelta() sin dejar escapar errores. Devuelve True si hay que reiniciar el Wi-Fi."""
        try:
            self.vuelta(ahora)
            self.en_linea = True
            self.fallas = 0
            return False
        except Exception as e:  # La red nunca debe detener la cuna.
            self.en_linea = False
            self.fallas += 1
            libre = gc.mem_free() if gc and hasattr(gc, "mem_free") else "?"
            print("red:", type(e).__name__, str(e)[:80], "· memoria libre:", libre)
            if self.fallas >= FALLAS_PARA_RECONECTAR:
                self.fallas = 0
                self.cliente.token = None   # sesión nueva al volver
                return True
            return False


class Control:
    """Sensores, LEDs y buzzer (núcleo 1). Nunca usa la red."""

    def __init__(self, cuna, agente, reproductor, luz, ultrasonico, ambiente, alertas_sonoras=True):
        self.cuna = cuna
        self.agente = agente
        self.reproductor = reproductor
        self.luz = luz
        self.ultrasonico = ultrasonico
        self.ambiente = ambiente
        self.alertas_sonoras = alertas_sonoras
        self.pausa_eventos = Plazo()
        ahora = ticks_ms()
        # [función, periodo en ms, próxima ejecución]
        self.tareas = [[self.tarea_movimiento, MS_MOVIMIENTO, ahora],
                       [self.tarea_ambiente, MS_AMBIENTE, ahora]]

    def alertar(self, ahora):
        if self.alertas_sonoras:
            self.reproductor.alertar(ahora, MS_ALERTA)

    def tarea_movimiento(self, ahora):
        # Se consultan siempre para que venzan (ver Plazo).
        en_pausa = self.pausa_eventos.activo(ahora)
        self.cuna.movimiento.activo(ahora)
        cambio = self.cuna.al_medir_distancia(self.ultrasonico.medir())
        if cambio is None:
            return
        self.cuna.movimiento.empezar(ahora, MS_MOVIMIENTO_RECIENTE)
        momento = momento_local()
        vigilando = self.cuna.vigilando(momento)
        if self.cuna.horarios is None:
            print("Movimiento ignorado: todavía no se leen las ventanas de la base")
            return
        if vigilando is False:
            print("Movimiento fuera de la ventana de vigilancia (%s, %d ventana(s) activa(s))"
                  % (texto_momento(momento), len(self.cuna.horarios)))
            return
        print("Movimiento (%s)" % texto_momento(momento))
        if vigilando:
            self.alertar(ahora)
        if not en_pausa:
            self.pausa_eventos.empezar(ahora, MS_ENTRE_EVENTOS_MOVIMIENTO)
            self.agente.encolar({"tipo": "movimiento", "descripcion": "Cambio de %.1f cm" % cambio})

    def tarea_ambiente(self, ahora):
        avisos = self.cuna.al_medir_ambiente(self.ambiente.medir(), ahora)
        if avisos:
            print("Fuera de rango:", ", ".join(avisos))
            self.alertar(ahora)
            self.agente.pedir_muestra = True    # que la alerta no espere al minuto

    def vuelta(self, ahora):
        for t in self.tareas:
            if ticks_diff(ahora, t[2]) >= 0:
                t[2] = ticks_add(ahora, t[1])
                try:
                    t[0](ahora)
                except Exception as e:          # un sensor no debe detener a los demás
                    print("sensores:", type(e).__name__, e)
        ahora = ticks_ms()                      # leer los sensores toma unos milisegundos
        self.luz.fijar(100 if self.agente.destello.activo(ahora) else self.cuna.luz)
        if self.reproductor.actualizar(ahora):
            self.luz.reaplicar()                # GP16 comparte el PWM con el buzzer

    def apagar(self):
        self.reproductor.buzzer.silencio()
        self.luz.fijar(0)


def bucle_control(control, agente):
    """Núcleo 1."""
    try:
        while agente.activo:
            try:
                control.vuelta(ticks_ms())
            except Exception as e:
                print("control:", type(e).__name__, e)
            time.sleep_ms(5)
    finally:
        control.apagar()


def principal():
    from perifericos import Buzzer, Luz, SensorAmbiente, Ultrasonico

    cfg = cargar_config()
    luz = Luz(cfg.get("pines_led", [16, 19, 22, 28]))
    reproductor = Reproductor(Buzzer(cfg.get("pin_buzzer", 17)))
    cuna = Cuna(cfg.get("umbral_movimiento_cm", 3.0))
    agente = Agente(cfg, cuna, reproductor)
    control = Control(cuna, agente, reproductor, luz,
                      Ultrasonico(cfg.get("pin_trig", 18), cfg.get("pin_echo", 15)),
                      SensorAmbiente(cfg.get("pin_dht", 8)),
                      cfg.get("alertas_sonoras", True))
    wifi = Wifi(cfg)
    wifi.conectado()        # enciende el Wi-Fi desde el núcleo 0, sin esperar a que conecte

    try:
        import _thread

        _thread.stack_size(PILA_NUCLEO_1)
        _thread.start_new_thread(bucle_control, (control, agente))
        en_hilo = True
    except ImportError:
        en_hilo = False     # sin hilos: todo corre aquí y se pausa durante cada petición

    proxima_red = ticks_ms()
    try:
        while True:
            ahora = ticks_ms()
            if not en_hilo:
                control.vuelta(ahora)
            agente.muestrear(ahora)
            if ticks_diff(ahora, proxima_red) >= 0:
                proxima_red = ticks_add(ahora, MS_RED)
                if not wifi.conectado():
                    agente.sin_red()
                elif agente.vuelta_segura(ahora):
                    wifi.reiniciar()
            time.sleep_ms(50 if en_hilo else 5)
    except KeyboardInterrupt:
        print("Detenido por el usuario")
    finally:
        agente.activo = False   # el núcleo 1 sale de su bucle
        time.sleep_ms(200)
        control.apagar()


if __name__ == "__main__":
    principal()
