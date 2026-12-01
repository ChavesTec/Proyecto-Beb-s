# ============================================================
# perifericos.py · Sensores, LEDs y buzzer de la cuna (MicroPython)
#
#   HC-SR04: TRIG -> GP18, ECHO -> GP15  ¡ECHO sale a 5 V! La Pico tolera
#            3.3 V: hace falta un divisor (p. ej. 1 kΩ en serie y 2 kΩ a GND).
#   DHT22:   DATA -> GP8 (resistencia de 10 kΩ a 3V3 si el módulo no la trae)
#   LEDs:    GP16, GP19, GP22 y GP28, cada uno con su resistencia
#   Buzzer:  GP17 (pasivo)
#
# Ojo: en la Pico, GP16 y GP17 comparten el mismo bloque PWM y, por lo tanto,
# la frecuencia. Cada nota del buzzer cambia también la del LED de GP16, que
# podría variar de brillo: por eso se llama a Luz.reaplicar() tras cada nota.
# ============================================================

import time

from machine import PWM, Pin, time_pulse_us

ESPERA_ECO_US = 30000
CICLO_BUZZER = 32768       # 50 %


class Ultrasonico:
    def __init__(self, pin_trig, pin_echo):
        self.trig = Pin(pin_trig, Pin.OUT)
        self.echo = Pin(pin_echo, Pin.IN)
        self.trig.value(0)

    def medir(self):
        """Distancia en cm, o None si no hubo eco."""
        self.trig.value(0)
        time.sleep_us(5)
        self.trig.value(1)
        time.sleep_us(10)
        self.trig.value(0)
        duracion = time_pulse_us(self.echo, 1, ESPERA_ECO_US)   # con límite: nunca se cuelga
        return None if duracion < 0 else duracion / 58


class SensorAmbiente:
    """DHT22: admite como máximo una lectura cada 2 s."""

    def __init__(self, pin):
        import dht

        self.sensor = dht.DHT22(Pin(pin))

    def medir(self):
        """(temperatura °C, humedad %), o None si el sensor no respondió."""
        try:
            self.sensor.measure()
            return self.sensor.temperature(), self.sensor.humidity()
        except Exception as e:
            print("DHT22:", type(e).__name__, e)
            return None


class Luz:
    def __init__(self, pines, frecuencia=1000):
        self.porcentaje = 0
        self.leds = []
        for numero in pines:
            led = PWM(Pin(numero))
            led.freq(frecuencia)
            led.duty_u16(0)
            self.leds.append(led)

    def fijar(self, porcentaje):
        """0..100 %. Solo escribe si cambió."""
        if porcentaje != self.porcentaje:
            self.porcentaje = porcentaje
            self.reaplicar()

    def reaplicar(self):
        # Curva cuadrática: el ojo nota más los cambios con poca luz.
        ciclo = self.porcentaje * self.porcentaje * 65535 // 10000
        for led in self.leds:
            led.duty_u16(ciclo)


class Buzzer:
    def __init__(self, pin):
        self.pwm = PWM(Pin(pin))
        self.pwm.freq(1000)     # la misma que los LEDs mientras no suena
        self.pwm.duty_u16(0)

    def tono(self, frecuencia):
        self.pwm.freq(frecuencia)
        self.pwm.duty_u16(CICLO_BUZZER)

    def silencio(self):
        self.pwm.duty_u16(0)
