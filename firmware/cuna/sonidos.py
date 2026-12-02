# ============================================================
# sonidos.py · EP03 Patrones de sonido del buzzer de la cuna (sin hardware ni red)
#
# La cuna tiene un buzzer pasivo: no reproduce MP3, solo notas. La app manda
# el comando audio_reproducir con {"patron": n} y n se busca en PATRONES.
# La app usa los mismos números y nombres (PATRONES_SONIDO en
# app/config/valores.py): para agregar un patrón hay que ponerlo en los dos
# lados (tests/test_firmware_cuna.py comprueba que coincidan).
#
# Nada aquí espera: actualizar() se llama muy seguido y cambia de nota cuando toca.
# ============================================================

import time

try:
    import _thread
    _nuevo_candado = _thread.allocate_lock
except ImportError:  # MicroPython sin hilos
    class _SinCandado:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    _nuevo_candado = _SinCandado

if hasattr(time, "ticks_ms"):
    ticks_ms, ticks_add, ticks_diff = time.ticks_ms, time.ticks_add, time.ticks_diff
else:
    def ticks_ms():
        return int(time.monotonic() * 1000)

    def ticks_add(t, delta):
        return t + delta

    def ticks_diff(a, b):
        return a - b


# número: (nombre, [(frecuencia Hz, ms sonando, ms en silencio), ...]). Se repite en bucle.
PATRONES = {
    1: ("Ascendente", [(2048, 200, 50), (2448, 200, 50), (2848, 200, 50), (3248, 200, 400)]),
    2: ("Descendente", [(3248, 200, 50), (2848, 200, 50), (2448, 200, 50), (2048, 200, 400)]),
    3: ("Arrullo", [(523, 600, 100), (659, 600, 100), (784, 600, 100), (659, 600, 100),
                    (587, 600, 100), (523, 900, 800)]),
    4: ("Latido", [(440, 90, 130), (392, 90, 700)]),
    5: ("Intermitente", [(2048, 500, 500)]),
}
PATRON_ALERTA = 1    # el patrón «ascendente» del prototipo

# «Hablar al bebé»: mientras el botón de la app está encendido, el buzzer da un
# tono continuo. No es voz en vivo: la app manda audio_reproducir {"modo": "hablar"}
# al encenderlo y audio_detener al apagarlo.
HABLAR = "hablar"
NOMBRE_HABLAR = "Hablar"
TONO_HABLAR = 660    # Hz


class Plazo:
    """Cuenta regresiva que los dos núcleos pueden usar.

    Al vencer se borra sola. Comparar con una hora vieja no sirve: ticks_diff
    cambia de signo a los ~6 días, y un plazo vencido volvería a verse activo.
    Por eso activo() debe consultarse seguido."""

    def __init__(self):
        self._fin = None
        self._candado = _nuevo_candado()

    def empezar(self, ahora, ms):
        """Dura hasta ahora + ms. Si ya terminaba más tarde, no se acorta."""
        nuevo = ticks_add(ahora, ms)
        with self._candado:
            if self._fin is None or ticks_diff(nuevo, self._fin) > 0:
                self._fin = nuevo

    def cancelar(self):
        with self._candado:
            self._fin = None

    def activo(self, ahora):
        with self._candado:
            if self._fin is not None and ticks_diff(self._fin, ahora) <= 0:
                self._fin = None
            return self._fin is not None


class Reproductor:
    """El núcleo 0 pide sonidos; solo actualizar() (núcleo 1) toca el buzzer.
    Una alerta interrumpe el sonido elegido en la app, que sigue al terminar ella."""

    def __init__(self, buzzer):
        self.buzzer = buzzer          # necesita tono(frecuencia) y silencio()
        self.numero = None            # patrón elegido en la app
        self.sonido = Plazo()
        self.alerta = Plazo()
        self._actual = None           # patrón que está sonando
        self._nota = 0
        self._encendido = False
        self._proximo = 0

    # ------------------------------------------------------------ órdenes
    def reproducir(self, numero, ahora, ms):
        """Repite el patrón durante ms o hasta detener(). False si no existe."""
        if isinstance(numero, bool) or not isinstance(numero, int) or numero not in PATRONES:
            return False
        self.sonido.cancelar()
        self.numero = numero
        self.sonido.empezar(ahora, ms)
        return True

    def hablar(self, ahora, ms):
        """Tono continuo hasta detener(). ms es solo un tope por si la app se cierra encendida."""
        self.sonido.cancelar()
        self.numero = HABLAR
        self.sonido.empezar(ahora, ms)

    def alertar(self, ahora, ms):
        self.alerta.empezar(ahora, ms)

    def detener(self):
        self.sonido.cancelar()
        self.alerta.cancelar()

    def sonando(self, ahora):
        """Nombre de lo que pidió la app y está sonando, o None."""
        if not self.sonido.activo(ahora):
            return None
        return NOMBRE_HABLAR if self.numero == HABLAR else PATRONES[self.numero][0]

    # ------------------------------------------------------ bucle (núcleo 1)
    def actualizar(self, ahora):
        """Devuelve True si cambió la frecuencia del buzzer."""
        hay_sonido = self.sonido.activo(ahora)
        if self.alerta.activo(ahora):
            numero = PATRON_ALERTA
        else:
            numero = self.numero if hay_sonido else None

        if numero != self._actual:
            self.buzzer.silencio()
            self._actual = numero
            self._nota, self._encendido, self._proximo = 0, False, ahora
            if numero == HABLAR:
                self.buzzer.tono(TONO_HABLAR)     # una sola vez: sin cortes mientras dure
                return True
        if numero is None or numero == HABLAR or ticks_diff(ahora, self._proximo) < 0:
            return False

        notas = PATRONES[numero][1]
        frecuencia, ms_sonando, ms_silencio = notas[self._nota]
        if not self._encendido:
            self.buzzer.tono(frecuencia)
            self._encendido = True
            self._proximo = ticks_add(ahora, ms_sonando)
            return True
        self.buzzer.silencio()
        self._encendido = False
        self._nota = (self._nota + 1) % len(notas)
        self._proximo = ticks_add(ahora, ms_silencio)
        return False
