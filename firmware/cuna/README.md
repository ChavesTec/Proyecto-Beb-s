# Firmware de la cuna inteligente (EP03)

MicroPython para una **Raspberry Pi Pico W** con un HC-SR04 (movimiento), un DHT22 (temperatura y
humedad), cuatro LEDs (luz nocturna) y un buzzer pasivo. Se basa en `NewMain.py`, el prototipo con
todos los sensores, y se conecta a Supabase según el contrato de
[README_BASE_DATOS.md](../../README_BASE_DATOS.md).

| Archivo | Para qué |
|---|---|
| `main.py` | Arranque, agente de red (núcleo 0) y control de sensores, LEDs y buzzer (núcleo 1) |
| `cuna.py` | Umbrales, movimiento, ventanas de vigilancia y cola de eventos (se prueba en la PC) |
| `sonidos.py` | Patrones de sonido y reproductor sin bloqueo (se prueba en la PC) |
| `perifericos.py` | HC-SR04, DHT22, LEDs y buzzer |
| `../comun/supabase_micro.py` | Cliente de Supabase (compartido). **Copie la versión actual**: la cuna usa `leer_horarios`, que es nuevo |
| `config.example.json` | Plantilla de `config.json` (credenciales: **no se sube a Git**) |

## Conexiones

Son las mismas de `NewMain.py` y se pueden cambiar en `config.json`.

| Pieza | Pin | Nota |
|---|---|---|
| HC-SR04 TRIG | **GP18** | |
| HC-SR04 ECHO | **GP15** | **Con divisor de voltaje** (p. ej. 1 kΩ en serie y 2 kΩ a GND): ECHO sale a 5 V y la Pico tolera 3.3 V |
| DHT22 DATA | **GP8** | 10 kΩ a 3V3 si el módulo no la trae |
| LEDs | **GP16, GP19, GP22, GP28** | Cada uno con su resistencia de 220–330 Ω |
| Buzzer pasivo | **GP17** | |

GP16 y GP17 comparten un bloque PWM de la Pico y, por lo tanto, la frecuencia. El firmware vuelve
a aplicar la luz después de cada nota para que ese LED no cambie de brillo. No hace falta mover cables.

## Núcleos

| Núcleo | Qué hace |
|---|---|
| **0** (bucle principal) | Wi-Fi y Supabase |
| **1** (`_thread`) | Sensores, LEDs y buzzer |

El chip Wi-Fi (CYW43) y la pila lwIP se atienden desde el núcleo 0. El núcleo 1 nunca usa la red, así
que una petición lenta no corta un sonido ni las lecturas. Los sensores empiezan aunque no haya
Wi-Fi. El ahorro de energía del Wi-Fi va apagado, la reconexión no bloquea, y tras 10 errores
seguidos se piden una conexión y una sesión nuevas.

## Patrones de sonido (HU-13)

El buzzer no puede reproducir MP3. La app manda `audio_reproducir` con `{"patron": n}`:

| n | Patrón |
|---|---|
| 1 | Ascendente (el del prototipo; también es el de las alertas) |
| 2 | Descendente |
| 3 | Arrullo |
| 4 | Latido |
| 5 | Intermitente |

El patrón se repite hasta recibir `audio_detener` o hasta cumplir `segundos_sonido` (60 en
`config.json`). Una alerta lo interrumpe 3 s y después continúa. «Detener» también calla la alerta
que esté sonando.

**Hablar al bebé:** no es voz en vivo. Al encender el botón «Hablar al bebé», la app manda
`audio_reproducir` con `{"modo": "hablar"}` y el buzzer da un tono continuo (660 Hz); al apagarlo
manda `audio_detener`. Si la app se cierra con el botón encendido, el tono se apaga solo a los
`segundos_hablar_max` (300 por defecto, opcional en `config.json`).

**Para agregar un patrón**, use el mismo número y nombre en `PATRONES` (`sonidos.py`) y en
`PATRONES_SONIDO` (`app/config/valores.py`). Las pruebas fallan si no coinciden.

## Cómo se comunica

| Qué | Cómo | Cada |
|---|---|---|
| Sesión e id | Cuenta del controlador A (`controlador-a@ecosistema.test`) y código `CUNA-001` | Al arrancar |
| Umbrales, repetición y luz | Lee `configuracion` | 2 s |
| Ventanas de movimiento | Lee `horarios` (tipo `movimiento`, activos) | 30 s |
| Vista en vivo | `registrar_senal` con `temperatura`, `humedad`, `luz_intensidad`, `movimiento`, `distancia_cm` y, si aplica, `reproduciendo` y `aviso` | ~4 s |
| Historial | Eventos `temperatura` y `humedad` | 1 min, y al avisar que algo salió del rango |
| Movimiento | Evento `movimiento`, solo dentro de una ventana | Como máximo, uno cada 10 s |
| Órdenes | `audio_reproducir`, `audio_detener`, `probar_luz` y `probar_buzzer`; otra orden → `fallido` | 2 s |

Los tiempos son mínimos: si una petición HTTPS tarda más, la siguiente vuelta espera.

Las alertas, incluido el envío por Telegram, las crea la base al recibir los eventos. La cuna **no**
inserta en `alertas`. Sin red, hasta 60 eventos esperan en RAM y se reenvían con su hora original
(RNF-17); se pierden si la placa se reinicia. Sin hora (NTP) ni red, no se guardan eventos.

## Qué cambia respecto a `NewMain.py`

| Antes | Ahora |
|---|---|
| Límites fijos: 30 °C y 79 % | Mínimos y máximos de la app (por defecto, 18–26 °C y 40–60 %) |
| Fuera de rango, el buzzer sonaba sin parar | Suena 3 s y repite cada `alerta_repeticion_min` (10 min), igual que la base |
| El movimiento siempre hacía sonar el buzzer | Solo dentro de una ventana de vigilancia (HU-10). **Sin ventanas activas en la app, no suena** |
| Los LEDs recorrían una lista de brillos | Usan la intensidad elegida en la app (HU-11) |

Para recibir alertas sin que suene el buzzer junto al bebé, ponga `"alertas_sonoras": false` en
`config.json`. Los patrones pedidos desde la app y «Probar buzzer» siguen sonando.

## Instalación (Thonny o mpremote)

1. Grabar MicroPython para **Pico W** en la placa.
2. Copiar `config.example.json` como `config.json` y completar el Wi-Fi, la URL del proyecto, la
   clave pública (anon) y la contraseña del controlador A. Nunca use la clave `service_role`.
3. Subir los archivos a la raíz de la placa y reiniciarla:

```powershell
mpremote cp firmware/cuna/main.py firmware/cuna/cuna.py firmware/cuna/sonidos.py firmware/cuna/perifericos.py firmware/comun/supabase_micro.py firmware/cuna/config.json :
```

4. En la app, la cuna pasa a «En línea». Para probar el movimiento, cree primero una ventana de
   vigilancia que incluya la hora actual y espere unos 30 s.

**La hora.** La cuna solo confía en su reloj después de sincronizarlo por NTP (en consola:
`hora: sincronizada por NTP`). Thonny pone la hora *local* de la PC al conectarse; antes la cuna la
tomaba como UTC, le restaba 6 h y veía todo el movimiento fuera de las ventanas. Mientras NTP no
responda, el movimiento se envía sin hora y la base decide con la suya. La consola muestra la hora
con la que decidió, p. ej. `Movimiento fuera de la ventana de vigilancia (mié 07:35 hora de CR, 1
ventana(s) activa(s))`. Si dice `todavía no se leen las ventanas de la base`, la cuna no ha podido
conectarse a Supabase.

La base de datos no necesita ninguna migración. El código `CUNA-001` debe estar dado de alta
(`supabase/seed.sql`).

## Pendiente de confirmar con hardware

- El firmware se probó en la PC con el hardware simulado (`tests/test_firmware_cuna.py`); falta
  probarlo en la placa.
- El volumen y las notas graves («Arrullo» y «Latido») dependen del buzzer. Conviene revisar el
  volumen antes de usarlo cerca de un bebé.
- `urequests` no valida el certificado TLS en la mayoría de las versiones de MicroPython.
