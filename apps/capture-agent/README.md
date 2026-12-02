# Vivoo Desktop

Este proceso se instala en la PC o mini PC que está dentro de la red de la
cancha. Es el único componente que accede a la cámara RTSP. La API cloud nunca
intenta conectarse a una IP privada de la cancha.

## Qué hace

- verifica la cámara desde la red local;
- graba únicamente mientras hay un partido activo y mantiene segmentos locales de cinco segundos;
- cuando no se conserva el partido completo, limita el disco a un búfer circular de aproximadamente un minuto;
- genera desde ese búfer la fuente exacta de los 30 segundos anteriores a cada highlight;
- sube el partido completo al cloud cuando se detiene la grabación o cambia la sesión;
- conserva una cola local de eventos si internet se corta;
- envía heartbeat y eventos a Vivoo cuando vuelve la conexión;
- ofrece una vista local para el dashboard en `http://127.0.0.1:8781`.
- detecta ambos brazos levantados con pose estimation durante una sesión activa, en toda la cancha;
- sigue cada gesto por su lugar en la cancha y descarta cuerpos fuera de la zona calibrada;
- informa FPS, latencia, personas visibles y salud del detector al dashboard y al cloud.

## Instalación de prueba

Requiere Python 3.12 y FFmpeg/FFprobe instalados en la máquina local. Para el
detector de gesto también se instala el extra `vision`; el modelo pose liviano se
descarga una vez en el primer inicio.

```bash
cd apps/capture-agent
python -m pip install -e '.[vision]'
cp config.example.json ~/.courtvision/agent.json
PYTHONPATH=src python -m main --config ~/.courtvision/agent.json
```

El archivo debe usar el token generado desde la configuración de la cámara del
dashboard. El token está vinculado a una sola cámara y vence en 30 días. La
contraseña RTSP se guarda solo en el equipo local con permisos restringidos.

## Comprobación local

```bash
curl http://127.0.0.1:8781/v1/status
curl -X POST http://127.0.0.1:8781/v1/check
```

El dashboard remoto busca este servicio en `127.0.0.1:8781`, por eso la vista de
comprobación funciona cuando el dueño abre la plataforma desde la PC de la
cancha. Desde otra ubicación se muestra el estado sincronizado, no el RTSP
directo.

## Repetición inmediata en la TV del club

Al terminar un partido, el video completo se arma en la PC del club en segundos
y queda disponible en `http://127.0.0.1:8781/v1/replays` (con soporte de rangos
para adelantar y retroceder). El panel de la app lo reproduce directamente
desde la PC: **Repetir último partido** en la cancha o **Pantalla completa** en
la biblioteca, sin esperar la subida ni el procesamiento en la nube. Se guardan
hasta 48 horas o 40 GB, siempre dejando 8 GB libres; los partidos que todavía
no se subieron nunca se borran.

## Cámaras 4K / 8 MP

- El detector intenta decodificar con la placa de video (`-hwaccel auto`) y
  vuelve a software si el equipo no la tiene.
- La vista previa se limita a 1280 px de ancho.
- El agente lee el códec y la resolución de lo grabado; el panel avisa si la
  cámara transmite en H.265. Configurarla en **H.264** (sin códec inteligente):
  así el partido se publica en segundos y se ve en cualquier TV o celular.
- En la nube, los partidos H.264 se publican sin recodificar (el panel dibuja
  la marca vivoo sobre el reproductor). H.265 se convierte a H.264 1080p. Los
  highlights conservan la resolución completa de la cámara.

## Cómo decide el detector

1. **Dos pasadas por cuadro.** El modelo de pose analiza la imagen completa y,
   aparte, la franja lejana de la cancha ampliada (`pose_far_zoom`). Un jugador
   en el fondo ocupa muy pocos píxeles en la imagen completa; en la franja
   ampliada se ve al doble de tamaño. Sin zona explícita (`pose_far_zone`) la
   franja es el 40 % superior y el 64 % central de la zona calibrada.
2. **Postura.** Ambas muñecas sobre los hombros, sobre los codos, separadas y a
   una altura parecida. La simetría descarta remates, bandejas y saques, donde
   un brazo apunta a la pelota y el otro queda armado a la altura del hombro.
3. **Gesto por lugar, no por identidad.** Una postura sostenida es una "racha"
   anclada donde está parado el jugador. Que dos jugadores se crucen o que el
   modelo duplique una detección no reinicia el conteo, y los brazos de un
   jugador nunca bloquean el gesto de otro.
4. **Disparo.** La racha dura `gesture_hold_seconds`, empezó con movimiento real
   en las muñecas y los brazos subieron desde abajo. Varios jugadores festejando
   a la vez (`gesture_merge_window_seconds`) son un solo highlight.

Con cámaras en vivo el lector descarta cuadros viejos: si la PC analiza más
lento que la cámara, siempre recibe la imagen más nueva en lugar de acumular
atraso. El motor funciona desde 2 FPS.

Los umbrales se administran desde la nube (`detector` en la configuración de la
cámara): el panel ofrece tres sensibilidades y el equipo de plataforma puede
ajustar valores puntuales por cámara sin visitar el club.

### Medición con un partido real

Primer club (cámara 2K a ~4 m detrás de un fondo, 30 minutos, 18 gestos
visibles, uno y dos jugadores):

| Versión | Gestos detectados | Falsos |
|---|---|---|
| 0.9.6 "Normal" | 0 / 18 | 0 |
| 0.9.6 "Alta" | 6 / 18 | 1 (remate) |
| 0.9.7 "Equilibrada" | 16 / 18 | 0 |

Los dos gestos restantes ocurrieron sobre la pared del fondo con los brazos
fuera del encuadre: la cámara debe mostrar esa pared completa.

## Validación del detector

La aceptación se mide por evento, no por precisión de frames. Copiá
`gesture-evaluation.example.json`, agregá videos de partidos y marcá en segundos
el inicio y final de cada gesto intencional. Luego ejecutá:

```bash
PYTHONPATH=src .venv/bin/python tools/evaluate_gestures.py gesture-evaluation.json
```

El comando devuelve recall, gestos perdidos, falsos positivos por hora y
latencia. Sale con código 0 únicamente cuando alcanza al menos 99% de recall y
como máximo 0,1 falsos positivos por hora. Los videos sin gestos son necesarios
para medir saques, remates y movimientos normales como casos negativos.

Para una primera prueba negativa sin copiar videos al repositorio, el evaluador
también acepta anotaciones COCO-17. El resultado es un límite superior: como el
dataset no contiene píxeles, se asume que la comprobación de movimiento local
pasó. Ejemplo con las poses CC BY 4.0 de
[PadelTracker100](https://doi.org/10.5281/zenodo.17020011):

```bash
.venv/bin/python tools/evaluate_coco_pose.py labels/*_pose.json
```

Esta prueba sirve para encontrar falsos candidatos durante saques y remates. La
aceptación comercial todavía requiere videos propios de cada ángulo de cámara,
con gestos intencionales etiquetados mediante `evaluate_gestures.py`.

## Empaquetado inicial

El shell de escritorio ya tiene configuración para generar instaladores
Windows/macOS/Linux:

```bash
pnpm install
pnpm --dir apps/desktop package
```

Este primer paquete requiere Python 3.12 y FFmpeg/FFprobe instalados en la PC.
El siguiente hardening puede incluir esos binarios dentro del instalador y
actualización automática; no cambia el flujo de clubes, QR o jugadores.
