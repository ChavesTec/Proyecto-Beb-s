"""Firmware de la cuna (firmware/cuna) en CPython, con el hardware y la red simulados."""
import importlib.util
import sys
import threading
import types
from pathlib import Path

import pytest

CARPETA = Path(__file__).resolve().parents[1] / "firmware" / "cuna"
COMUN = CARPETA.parent / "comun"


class _Pin:
    IN, OUT = 0, 1

    def __init__(self, numero, modo=None):
        self.numero = numero

    def value(self, v=None):
        return 0


class _PWM:
    def __init__(self, pin):
        self.numero, self.ciclo, self.frecuencia, self.escrituras = pin.numero, None, None, 0

    def freq(self, f):
        self.frecuencia = f

    def duty_u16(self, v):
        self.ciclo = v
        self.escrituras += 1


sys.modules.setdefault("network", types.SimpleNamespace(STA_IF=0, WLAN=None))
sys.modules.setdefault("urequests", types.SimpleNamespace(request=None))
sys.path.insert(0, str(CARPETA))
sys.path.insert(0, str(COMUN))

# machine solo mientras se importa perifericos: otras pruebas ponen su propio módulo.
_previo = sys.modules.get("machine")
sys.modules["machine"] = types.SimpleNamespace(Pin=_Pin, PWM=_PWM, time_pulse_us=lambda *a: -1)
import perifericos  # noqa: E402

if _previo is None:
    del sys.modules["machine"]
else:
    sys.modules["machine"] = _previo
import cuna as logica  # noqa: E402
import sonidos  # noqa: E402
import supabase_micro  # noqa: E402
from cuna import Cola, Cuna, en_ventana  # noqa: E402
from sonidos import PATRONES, Plazo, Reproductor  # noqa: E402

_spec = importlib.util.spec_from_file_location("cuna_main", CARPETA / "main.py")
firmware = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(firmware)

HORA = "2026-12-01T10:00:00Z"
CONFIG = {"temp_min": 18, "temp_max": 26, "hum_min": 40, "hum_max": 60,
          "alerta_repeticion_min": 10, "luz_intensidad": 0}


class BuzzerFalso:
    def __init__(self):
        self.suena = None
        self.notas = []

    def tono(self, frecuencia):
        self.suena = frecuencia
        self.notas.append(frecuencia)

    def silencio(self):
        self.suena = None


class ClienteFalso:
    def __init__(self, config=None, comandos=None, horarios=None):
        self.config = dict(CONFIG, **(config or {}))
        self.comandos = comandos or []
        self.horarios = horarios or []
        self.senales, self.eventos, self.marcas, self.hilos = [], [], [], set()
        self.error_eventos = None
        self.token = "jwt"

    def iniciar_sesion(self):
        self.hilos.add(threading.get_ident())

    def id_dispositivo(self, codigo):
        assert codigo == "CUNA-001"
        return "uuid-cuna"

    def leer_config(self, dispositivo_id, columnas):
        self.hilos.add(threading.get_ident())
        return {c: self.config[c] for c in columnas.split(",")}

    def leer_horarios(self, dispositivo_id, tipo):
        assert tipo == "movimiento"
        return self.horarios

    def comandos_pendientes(self, dispositivo_id):
        pendientes, self.comandos = self.comandos, []
        return pendientes

    def marcar_comando(self, comando_id, estado, resultado=None, ejecutado_en=None):
        self.marcas.append((comando_id, estado, resultado))

    def registrar_senal(self, dispositivo_id, lectura):
        self.senales.append(lectura)

    def insertar_evento(self, evento):
        if self.error_eventos:
            raise self.error_eventos
        self.eventos.append(evento)


@pytest.fixture(autouse=True)
def reloj(monkeypatch):
    """Hora fija y ticks controlados por la prueba."""
    ticks = [0]
    monkeypatch.setattr(firmware, "ticks_ms", lambda: ticks[0])
    monkeypatch.setattr(firmware, "ahora_iso", lambda: HORA)
    monkeypatch.setattr(firmware, "sincronizar_hora", lambda: True)
    return ticks


def _armar(cliente=None, **opciones):
    c = Cuna()
    r = Reproductor(BuzzerFalso())
    a = firmware.Agente({"codigo_dispositivo": "CUNA-001"}, c, r, cliente or ClienteFalso())
    medidas = types.SimpleNamespace(distancia=20.0, ambiente=(22.0, 50.0))
    control = firmware.Control(c, a, r, perifericos.Luz([16, 19, 22, 28]),
                               types.SimpleNamespace(medir=lambda: medidas.distancia),
                               types.SimpleNamespace(medir=lambda: medidas.ambiente), **opciones)
    return c, r, a, control, medidas


# ------------------------------------------------------- contrato con la app
def test_mismos_patrones_valores_y_comandos_que_la_app():
    from app.config.valores import COMANDOS_POR_TIPO, PATRONES_SONIDO, PREDETERMINADOS, TIPOS_EVENTO

    assert {n: p[0] for n, p in PATRONES.items()} == PATRONES_SONIDO
    c, base = Cuna(), PREDETERMINADOS["cuna"]
    assert c.rangos == {"temperatura": (base["temp_min"], base["temp_max"]),
                        "humedad": (base["hum_min"], base["hum_max"])}
    assert (c.repeticion_min, c.luz) == (base["alerta_repeticion_min"], base["luz_intensidad"])
    assert {"temperatura", "humedad", "movimiento"} <= set(TIPOS_EVENTO)
    _, _, a, _, _ = _armar()
    for tipo in COMANDOS_POR_TIPO["cuna"]:
        assert a.ejecutar_comando({"tipo": tipo, "parametros": {"patron": 1}})[0] == "ejecutado"


def test_la_app_manda_el_numero_del_patron():
    from app.ui.pantallas.paneles import PanelCuna

    enviados = []
    panel = types.SimpleNamespace(
        var_patron=types.SimpleNamespace(get=lambda: 3), btn_reproducir=None,
        pantalla=types.SimpleNamespace(enviar_comando=lambda *a: enviados.append(a[:3])))
    PanelCuna._reproducir(panel)
    assert enviados == [("audio_reproducir", {"patron": 3}, None)]


def test_boton_hablar_se_enciende_solo_si_la_orden_se_envia_y_se_apaga():
    from app.ui.pantallas.paneles import PanelCuna

    enviados, aceptar = [], [True]

    def enviar(tipo, parametros, boton, al_enviar):
        enviados.append((tipo, parametros))
        if aceptar[0]:
            al_enviar({"id": len(enviados)})

    panel = types.SimpleNamespace(hablando=False, _id_hablar=None, btn_hablar=None,
                                  pantalla=types.SimpleNamespace(enviar_comando=enviar))
    panel._pintar_hablar = lambda: None
    panel._fijar_hablar = lambda *a: PanelCuna._fijar_hablar(panel, *a)

    aceptar[0] = False                      # p. ej. canceló el aviso de «sin conexión»
    PanelCuna._alternar_hablar(panel)
    assert not panel.hablando
    aceptar[0] = True
    PanelCuna._alternar_hablar(panel)
    assert panel.hablando and panel._id_hablar == 2
    PanelCuna.al_comando(panel, {"id": 2, "estado": "ejecutado"})
    assert panel.hablando
    PanelCuna._alternar_hablar(panel)
    assert not panel.hablando
    assert enviados == [("audio_reproducir", {"modo": "hablar"}), ("audio_reproducir", {"modo": "hablar"}),
                        ("audio_detener", None)]
    PanelCuna._alternar_hablar(panel)
    PanelCuna.al_comando(panel, {"id": 4, "estado": "fallido"})   # la cuna lo rechazó
    assert not panel.hablando


# ------------------------------------------------------------------ sonidos
@pytest.mark.parametrize("numero", PATRONES)
def test_cada_patron_toca_sus_notas_y_se_repite(numero):
    b = BuzzerFalso()
    r = Reproductor(b)
    notas = PATRONES[numero][1]
    total = sum(n[1] + n[2] for n in notas)
    assert r.reproducir(numero, 0, total * 2)
    for t in range(0, total * 2):
        r.actualizar(t)
    assert b.notas == [n[0] for n in notas] * 2
    r.actualizar(total * 2)
    assert b.suena is None and r.sonando(total * 2) is None


@pytest.mark.parametrize("numero", [None, 0, 99, "1", True, 1.0, [1], {}])
def test_patron_invalido_no_interrumpe_lo_que_suena(numero):
    r = Reproductor(BuzzerFalso())
    r.reproducir(3, 0, 5000)
    assert r.reproducir(numero, 0, 5000) is False
    assert r.sonando(10) == "Arrullo"


def test_alerta_interrumpe_y_luego_sigue_el_sonido():
    b = BuzzerFalso()
    r = Reproductor(b)
    r.reproducir(3, 0, 60_000)
    r.actualizar(0)
    assert b.suena == 523
    r.alertar(10, 3000)
    r.actualizar(10)
    assert b.suena == 2048
    r.actualizar(3010)
    assert b.suena == 523
    r.alertar(3020, 3000)
    r.detener()
    r.actualizar(3030)
    assert b.suena is None


def test_hablar_es_un_tono_continuo_hasta_detener():
    b = BuzzerFalso()
    r = Reproductor(b)
    r.hablar(0, 300_000)
    for t in range(0, 5000, 5):
        r.actualizar(t)
    assert b.notas == [660] and b.suena == 660         # sin cortes ni notas nuevas
    assert r.sonando(5000) == "Hablar"
    r.alertar(5000, 3000)
    r.actualizar(5000)
    assert b.suena == 2048
    r.actualizar(8000)
    assert b.suena == 660                              # tras la alerta sigue el tono
    r.detener()
    r.actualizar(8005)
    assert b.suena is None and r.sonando(8005) is None


def test_hablar_se_apaga_solo_si_la_app_no_lo_detiene():
    r = Reproductor(BuzzerFalso())
    r.hablar(0, 1000)
    assert r.sonando(999) == "Hablar" and r.sonando(1000) is None


def test_repetir_un_sonido_con_menos_tiempo_lo_acorta():
    r = Reproductor(BuzzerFalso())
    r.reproducir(1, 0, 60_000)
    r.reproducir(2, 0, 1000)
    assert r.sonando(999) == "Descendente" and r.sonando(1000) is None


def test_plazo_vencido_no_revive_cuando_ticks_da_la_vuelta(monkeypatch):
    periodo = 1 << 30                     # ticks de MicroPython en la Pico
    monkeypatch.setattr(sonidos, "ticks_add", lambda t, d: (t + d) % periodo)
    monkeypatch.setattr(sonidos, "ticks_diff",
                        lambda a, b: ((a - b + periodo // 2) % periodo) - periodo // 2)
    p = Plazo()
    p.empezar(periodo - 500, 1000)        # cruza la vuelta del contador
    assert p.activo(periodo - 1) and p.activo(499)
    assert not p.activo(500)
    assert not p.activo(periodo // 2 + 1000)


# ------------------------------------------------------------------- lógica
NOCHE = {"dias": [6], "hora_inicio": "22:00:00", "hora_fin": "06:00:00"}    # sábado, cruza la semana


@pytest.mark.parametrize("dia, hora, dentro", [
    (6, 21 * 60 + 59, False), (6, 22 * 60, True), (0, 0, True), (0, 5 * 60 + 59, True),
    (0, 6 * 60, False), (5, 23 * 60, False), (1, 60, False)])
def test_ventana_igual_que_la_base(dia, hora, dentro):
    assert en_ventana([NOCHE], dia, hora) is dentro
    assert en_ventana([], dia, hora) is False


def test_momento_local_usa_hora_de_costa_rica_y_domingo_cero(monkeypatch):
    import calendar
    import time as reloj_real

    utc = calendar.timegm((2026, 12, 6, 3, 30, 0))        # domingo 03:30 UTC = sábado 21:30 local
    monkeypatch.setattr(logica, "time", types.SimpleNamespace(
        time=lambda: utc, gmtime=lambda s=None: reloj_real.gmtime(utc if s is None else s)))
    monkeypatch.setitem(logica.RELOJ, "ntp", True)
    assert logica.momento_local() == (6, 21 * 60 + 30)
    utc = calendar.timegm((2021, 1, 1, 0, 0, 0))
    assert logica.momento_local() is None                 # reloj sin sincronizar


def test_sin_ntp_no_se_confia_en_la_hora_que_puso_thonny(monkeypatch):
    """Thonny pone la hora LOCAL de la PC: el año es válido, pero no es UTC."""
    import calendar
    import time as reloj_real

    local_como_utc = calendar.timegm((2026, 12, 2, 13, 35, 0))   # 13:35 en Costa Rica
    monkeypatch.setattr(logica, "time", types.SimpleNamespace(
        time=lambda: local_como_utc,
        gmtime=lambda s=None: reloj_real.gmtime(local_como_utc if s is None else s)))
    monkeypatch.setitem(logica.RELOJ, "ntp", False)
    assert logica.momento_local() is None                 # antes daba 07:35 y todo quedaba fuera
    assert logica.reloj_en_hora() is False


def test_consola_dice_la_hora_con_la_que_decidio():
    assert firmware.texto_momento((3, 13 * 60 + 35)) == "mié 13:35 hora de CR"
    assert firmware.texto_momento(None) == "sin hora: decide la base"


def test_movimiento_compara_con_la_ultima_distancia_valida():
    c = Cuna(umbral_cm=3.0)
    medidas = [20.0, 22.9, None, 25.9, 26.0]
    assert [c.al_medir_distancia(m) is not None for m in medidas] == [False, False, False, True, False]


def test_avisa_al_salir_del_rango_y_repite_segun_la_configuracion():
    c = Cuna()
    c.aplicar_config(dict(CONFIG, temp_min="20.00", temp_max="25.00", alerta_repeticion_min=5))
    assert c.al_medir_ambiente((25, 60), 0) == []                      # los bordes están en rango
    assert c.al_medir_ambiente((25.1, 60.1), 2000) == ["temperatura_alta", "humedad_alta"]
    assert c.al_medir_ambiente((26, 70), 4000) == []
    assert c.al_medir_ambiente((22, 50), 6000) == []
    assert c.al_medir_ambiente((26, 50), 8000) == []                   # vuelve a salir: no repite antes
    assert c.al_medir_ambiente((26, 30), 10_000) == ["humedad_baja"]
    assert c.al_medir_ambiente((26, 50), 302_000) == ["temperatura_alta"]


def test_config_invalida_se_ignora():
    c = Cuna()
    c.aplicar_config({"temp_min": 30, "temp_max": 20, "hum_min": None, "hum_max": 60, "luz_intensidad": "x"})
    assert c.rangos == {"temperatura": (18.0, 26.0), "humedad": (40.0, 60.0)} and c.luz == 0


def test_dht_avisa_tras_varias_fallas_y_se_recupera():
    c = Cuna()
    c.al_medir_ambiente((22.04, 50), 0)
    c.al_medir_ambiente(None, 2000)
    assert c.lectura(2000)["temperatura"] == 22.0 and len(c.muestras()) == 2
    c.al_medir_ambiente(None, 4000)
    c.al_medir_ambiente(None, 6000)
    assert c.muestras() == [] and "aviso" in c.lectura(6000)
    c.al_medir_ambiente((23, 51), 8000)
    assert "aviso" not in c.lectura(8000)


def test_cola_limita_el_envio_y_soporta_llenarse_mientras_envia():
    c = Cola(maximo=3)
    for i in range(4):
        c.agregar(i)
    enviados = []
    c.enviar(enviados.append, maximo=1)
    assert enviados == [1] and c.elementos == [2, 3]

    c.agregar(4)
    c.enviar(lambda e: c.agregar(5), maximo=1)      # la cola llena descartó el 2 durante el envío
    assert c.elementos == [3, 4, 5]


# ------------------------------------------------------ control (núcleo 1)
def _ventana(monkeypatch, c, momento=(1, 600), horarios=({"dias": [1], "hora_inicio": "09:00:00",
                                                          "hora_fin": "11:00:00"},)):
    monkeypatch.setattr(firmware, "momento_local", lambda: momento)
    c.horarios = list(horarios) if horarios is not None else None


def test_movimiento_dentro_de_la_ventana_suena_y_limita_los_eventos(monkeypatch):
    c, r, a, control, m = _armar()
    _ventana(monkeypatch, c)
    for i in range(12):
        m.distancia = 20.0 + 10 * (i % 2)
        control.tarea_movimiento(i * 1000)
    assert r.alerta.activo(11_000) and c.lectura(11_000)["movimiento"] is True
    assert len(a.cola) == 2                       # segundos 1 y 11
    assert a.cola.elementos[0] == {"tipo": "movimiento", "descripcion": "Cambio de 10.0 cm",
                                   "ocurrido_en": HORA}


@pytest.mark.parametrize("momento, horarios", [((1, 660), "normal"), ((1, 600), []), ((1, 600), None)])
def test_movimiento_fuera_de_la_ventana_ni_suena_ni_se_envia(monkeypatch, momento, horarios):
    c, r, a, control, m = _armar()
    if horarios == "normal":
        _ventana(monkeypatch, c, momento)
    else:
        _ventana(monkeypatch, c, momento, horarios)
    control.tarea_movimiento(0)
    m.distancia = 40.0
    control.tarea_movimiento(1000)
    assert not r.alerta.activo(1000) and len(a.cola) == 0


def test_sin_hora_decide_la_base_si_hay_red(monkeypatch):
    monkeypatch.setattr(firmware, "ahora_iso", lambda: None)
    for en_linea, esperados in ((True, 1), (False, 0)):
        c, r, a, control, m = _armar()
        _ventana(monkeypatch, c, None)
        a.en_linea = en_linea
        control.tarea_movimiento(0)
        m.distancia = 40.0
        control.tarea_movimiento(1000)
        assert len(a.cola) == esperados and not r.alerta.activo(1000)


def test_alertas_sonoras_se_pueden_apagar_sin_perder_la_alerta():
    c, r, a, control, m = _armar(alertas_sonoras=False)
    m.ambiente = (35.0, 50.0)
    control.tarea_ambiente(0)
    assert not r.alerta.activo(0) and a.pedir_muestra is True


def test_luz_de_la_base_y_destello(reloj):
    c, r, a, control, _ = _armar()
    c.luz = 50
    control.vuelta(0)
    assert {led.ciclo for led in control.luz.leds} == {65535 // 4}
    assert a.ejecutar_comando({"tipo": "probar_luz"}) == ("ejecutado", None)
    control.vuelta(0)
    assert {led.ciclo for led in control.luz.leds} == {65535}
    reloj[0] = firmware.MS_PRUEBA_LUZ
    control.vuelta(reloj[0])
    assert {led.ciclo for led in control.luz.leds} == {65535 // 4}


def test_cada_nota_vuelve_a_aplicar_la_luz():
    """GP16 (LED) y GP17 (buzzer) comparten el bloque PWM de la Pico."""
    _, r, _, control, _ = _armar()
    control.vuelta(0)
    antes = control.luz.leds[0].escrituras
    r.reproducir(1, 0, 1000)
    control.vuelta(0)
    assert control.luz.leds[0].escrituras == antes + 1


def test_un_sensor_con_error_no_detiene_el_sonido_y_al_salir_se_apaga(monkeypatch):
    _, r, a, control, _ = _armar()

    def falla():
        a.activo = False
        raise OSError("sensor")

    control.ultrasonico.medir = falla
    control.cuna.luz = 80
    r.reproducir(3, 0, 5000)
    monkeypatch.setattr(firmware.time, "sleep_ms", lambda ms: None, raising=False)
    firmware.bucle_control(control, a)
    assert r.buzzer.notas == [523] and r.buzzer.suena is None
    assert control.cuna.temperatura == 22.0                # el DHT22 sí se leyó
    assert {led.ciclo for led in control.luz.leds} == {0}


# --------------------------------------------------------- agente (núcleo 0)
def test_vuelta_aplica_la_base_y_envia_senal_y_muestras():
    cliente = ClienteFalso(config={"temp_max": 30, "luz_intensidad": 25}, horarios=[NOCHE])
    c, _, a, control, _ = _armar(cliente)
    control.tarea_ambiente(0)
    a.muestrear(0)
    assert a.vuelta_segura(0) is False and a.en_linea
    assert c.rangos["temperatura"] == (18.0, 30.0) and c.luz == 25 and c.horarios == [NOCHE]
    assert cliente.senales == [{"temperatura": 22.0, "humedad": 50.0, "luz_intensidad": 25,
                                "movimiento": False, "distancia_cm": None}]
    assert [(e["tipo"], e["valor"], e["unidad"], e["dispositivo_id"], e["ocurrido_en"])
            for e in cliente.eventos] == [("temperatura", 22.0, "°C", "uuid-cuna", HORA),
                                          ("humedad", 50.0, "%", "uuid-cuna", HORA)]
    for t in (2000, 4000):
        a.vuelta_segura(t)
    assert len(cliente.senales) == 2                       # cada 4 s (contrato: 5 s)


def test_muestra_cada_minuto_o_al_salir_del_rango():
    _, _, a, control, m = _armar()
    a.muestrear(0)
    assert len(a.cola) == 0                                # el DHT22 aún no se ha leído
    control.tarea_ambiente(0)
    a.muestrear(100)
    a.muestrear(59_000)
    assert len(a.cola) == 2
    m.ambiente = (35.0, 50.0)
    control.tarea_ambiente(59_500)
    a.muestrear(59_600)
    assert len(a.cola) == 4
    a.muestrear(60_200)
    assert len(a.cola) == 4                                # el minuto se cuenta desde la última
    a.muestrear(119_600)
    assert len(a.cola) == 6


def test_al_arrancar_sin_hora_ni_red_la_muestra_espera(monkeypatch):
    hora = [None]
    monkeypatch.setattr(firmware, "ahora_iso", lambda: hora[0])
    _, _, a, control, m = _armar()
    m.ambiente = (35.0, 50.0)
    control.tarea_ambiente(0)
    a.muestrear(0)
    assert len(a.cola) == 0 and a.pedir_muestra
    hora[0] = HORA
    a.muestrear(50)
    assert len(a.cola) == 2


def test_comandos_de_sonido():
    cliente = ClienteFalso(comandos=[
        {"id": 1, "tipo": "audio_reproducir", "parametros": {"patron": 3}},
        {"id": 2, "tipo": "audio_reproducir", "parametros": {"audio_id": "x", "archivo_path": "a.mp3"}},
        {"id": 3, "tipo": "audio_reproducir", "parametros": None},
        {"id": 4, "tipo": "tomar_foto", "parametros": {}}])
    _, r, a, _, _ = _armar(cliente)
    a.vuelta(0)
    assert cliente.marcas[0] == (1, "ejecutado", "Arrullo")
    assert [m[:2] for m in cliente.marcas[1:]] == [(2, "fallido"), (3, "fallido"), (4, "fallido")]
    assert cliente.senales[0]["reproduciendo"] == "Arrullo"
    assert r.sonando(59_999) and not r.sonando(60_000)     # 60 s como máximo por defecto
    r.reproducir(3, 60_000, 60_000)
    cliente.comandos = [{"id": 5, "tipo": "audio_detener", "parametros": {}}]
    a.vuelta(60_000)
    assert cliente.marcas[-1] == (5, "ejecutado", None) and r.sonando(60_000) is None
    cliente.comandos = [{"id": 6, "tipo": "audio_reproducir", "parametros": {"modo": "hablar"}}]
    a.vuelta(62_000)
    assert cliente.marcas[-1] == (6, "ejecutado", "Hablar")
    # ejecutar_comando toma la hora de ticks_ms(), que la prueba deja en 0
    assert r.sonando(299_999) == "Hablar"   # tope de 5 min por defecto
    assert r.sonando(300_000) is None


def test_sin_red_se_conserva_y_un_rechazo_no_traba_la_cola():
    cliente = ClienteFalso()
    _, _, a, _, _ = _armar(cliente)
    a.encolar({"tipo": "movimiento"})
    for error in (OSError("sin red"), firmware.ErrorSupabase(503), firmware.ErrorSupabase(401)):
        cliente.error_eventos = error
        a.vuelta_segura(0)
        assert len(a.cola) == 1 and not a.en_linea
    cliente.error_eventos = firmware.ErrorSupabase(400, "check")
    a.vuelta_segura(0)
    assert len(a.cola) == 0 and a.en_linea


def test_tras_muchas_fallas_pide_wifi_y_sesion_nuevos():
    cliente = ClienteFalso()
    _, _, a, _, _ = _armar(cliente)
    a.vuelta = lambda ahora: (_ for _ in ()).throw(OSError("ECONNRESET"))
    pedidos = [a.vuelta_segura(i) for i in range(firmware.FALLAS_PARA_RECONECTAR)]
    assert pedidos == [False] * (firmware.FALLAS_PARA_RECONECTAR - 1) + [True]
    assert cliente.token is None and a.fallas == 0


def test_wifi_reintenta_sin_bloquear(monkeypatch, reloj):
    estado = types.SimpleNamespace(conectada=False, conexiones=0, pm=None)

    class _WLAN:
        def isconnected(self):
            return estado.conectada

        def active(self, v=None):
            return True

        def config(self, pm=None):
            estado.pm = pm

        def connect(self, ssid, clave):
            estado.conexiones += 1

        def disconnect(self):
            estado.conectada = False

    monkeypatch.setattr(firmware.network, "WLAN", lambda modo: _WLAN(), raising=False)
    w = firmware.Wifi({"wifi_ssid": "casa", "wifi_clave": "x"})
    assert w.conectado() is False and w.conectado() is False
    assert estado.conexiones == 1 and estado.pm == firmware.PM_SIN_AHORRO
    reloj[0] = 30_000
    w.conectado()
    assert estado.conexiones == 2
    estado.conectada = True
    assert w.conectado() is True
    w.reiniciar()
    assert w.conectado() is False and estado.conexiones == 3


def test_la_red_corre_en_el_nucleo_0_y_los_sensores_en_el_1(monkeypatch):
    """principal() completo: la red en el hilo principal y los sensores en el otro."""
    import _thread

    cliente = ClienteFalso()
    hilos_sensor = set()
    vueltas = [0]
    terminado = threading.Event()

    class Ambiente:
        def __init__(self, pin):
            assert pin == 8

        def medir(self):
            hilos_sensor.add(threading.get_ident())
            return 22.0, 50.0

    def iniciar(funcion, argumentos):
        def correr():
            funcion(*argumentos)
            terminado.set()
        threading.Thread(target=correr, daemon=True).start()

    def dormir(ms):
        if threading.get_ident() != principal:
            threading.Event().wait(0.002)
        elif ms == 200:                # espera final de principal()
            terminado.wait(2)
        else:
            vueltas[0] += 1
            if (hilos_sensor and cliente.senales) or vueltas[0] > 500:
                raise KeyboardInterrupt
            threading.Event().wait(0.002)

    principal = threading.get_ident()
    monkeypatch.setattr(_thread, "start_new_thread", iniciar)
    monkeypatch.setattr(_thread, "stack_size", lambda n: 0)
    monkeypatch.setattr(firmware.time, "sleep_ms", dormir, raising=False)
    monkeypatch.setattr(firmware, "cargar_config", lambda: {
        "codigo_dispositivo": "CUNA-001", "supabase_url": "", "supabase_anon_key": "",
        "correo_controlador": "", "clave_controlador": ""})
    monkeypatch.setattr(firmware, "ClienteSupabase", lambda *a: cliente)
    monkeypatch.setattr(firmware, "Wifi", lambda cfg: types.SimpleNamespace(conectado=lambda: True))
    monkeypatch.setattr(perifericos, "SensorAmbiente", Ambiente)
    monkeypatch.setattr(perifericos.Ultrasonico, "medir", lambda self: None)
    firmware.principal()

    assert terminado.is_set()                              # el núcleo 1 salió de su bucle
    assert cliente.hilos == {principal}
    assert hilos_sensor and principal not in hilos_sensor


# ------------------------------------------------------------------ cliente
def test_leer_horarios_pide_solo_los_activos(monkeypatch):
    c = supabase_micro.ClienteSupabase("http://x", "anon", "a@b", "clave")
    pedidos = []
    monkeypatch.setattr(c, "_pedir", lambda metodo, ruta: pedidos.append((metodo, ruta)) or [NOCHE])
    assert c.leer_horarios("uuid-cuna", "movimiento") == [NOCHE]
    metodo, ruta = pedidos[0]
    assert metodo == "GET" and ruta.startswith("/rest/v1/horarios?select=dias,hora_inicio,hora_fin")
    for filtro in ("activo=eq.true", "tipo=eq.movimiento", "dispositivo_id=eq.uuid-cuna"):
        assert filtro in ruta
